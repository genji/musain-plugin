"""The plugin's side of the learning commons.

What happens on this computer:
  - `musain commons join/install` connect to the shared server and install a task. The installed
    SKILL.md holds the skill the SERVER drew for this user and period (the plugin never draws). At the
    start of a session after the period ended, the plugin asks the server for the next draw and rewrites
    the file. (A first design had SKILL.md run a command that printed the instructions; in a real session
    the assistant refused to follow instructions fetched that way, so the text is now in the file itself.)
  - Every session is logged in full, here only (table session_log), once a commons task is installed.
  - For each session where a commons task was in use, one report is built from a fixed list of fields
    (see REPORT_FIELDS). `musain commons preview` prints exactly what would be sent.
  - Optionally, corrections the user made are sorted into the area's list by a prompt run on this
    computer; only the counts go into the report. The same call judges whether the session needed each
    installed task it did not load; only true or false goes into the report (field "fits").
"""

import datetime
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import backup, kinds, provenance, store as db

FORMAT = 1
REPORT_FIELDS = ("format", "report_id", "pseudonym", "task", "skill", "assignment_id", "day", "tool", "model",
                 "model_group", "loaded", "metrics", "corrections", "upstream", "activity", "session_key")
OPTIONAL_FIELDS = ("upstream", "activity", "session_key", "community", "fits")      # a server from before these fields refuses them; send without
PUBLIC = "public"
TIMEOUT = 4
UNREACHABLE = {}   # server address -> when this process last failed to reach it (see call)
REBUILD_DAYS = 14          # reports of sessions this recent are rebuilt, so a late metric gets sent
LOG_DAYS = 30              # the session log on this computer is pruned after this many days
SHELL_KEEP = 4000
CLOCK_SLACK = 300         # the server's clock and this one may differ a little

SCHEMA = """
CREATE TABLE IF NOT EXISTS session_log (id INTEGER PRIMARY KEY, ts REAL, session TEXT, kind TEXT, data TEXT);
CREATE INDEX IF NOT EXISTS session_log_session ON session_log (session, id);
CREATE TABLE IF NOT EXISTS commons_pseudonyms (community TEXT PRIMARY KEY, pseudonym TEXT);
CREATE TABLE IF NOT EXISTS commons_tasks (name TEXT PRIMARY KEY, community TEXT, area TEXT, folder TEXT, ts REAL,
    description TEXT);
CREATE TABLE IF NOT EXISTS commons_assignments (assignment_id INTEGER PRIMARY KEY, task TEXT, skill TEXT,
    chance REAL, start REAL, end REAL, text TEXT, note TEXT, spec TEXT, previous TEXT, noticed INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS commons_reports (report_id TEXT PRIMARY KEY, session TEXT, task TEXT, body TEXT,
    sent_hash TEXT, sent_ts REAL, evidence INTEGER);
CREATE TABLE IF NOT EXISTS commons_collections (name TEXT PRIMARY KEY, tasks TEXT, synced REAL);
CREATE TABLE IF NOT EXISTS commons_notices (id INTEGER PRIMARY KEY, text TEXT);
CREATE TABLE IF NOT EXISTS commons_corrections (session TEXT, task TEXT, counts TEXT, items TEXT, ts REAL,
    PRIMARY KEY (session, task));
CREATE TABLE IF NOT EXISTS commons_built (report_id TEXT PRIMARY KEY, source TEXT);
CREATE TABLE IF NOT EXISTS commons_accepted (task TEXT, spec_hash TEXT, ts REAL, PRIMARY KEY (task, spec_hash));
CREATE TABLE IF NOT EXISTS commons_list (name TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS commons_sentences (id INTEGER PRIMARY KEY, session TEXT, task TEXT, quote TEXT, text TEXT,
    status TEXT, reason TEXT, ts REAL, sent_ts REAL, UNIQUE (session, task, quote));
CREATE TABLE IF NOT EXISTS commons_servers (url TEXT PRIMARY KEY, token TEXT, added REAL);
CREATE TABLE IF NOT EXISTS commons_pseudonyms_at (server TEXT, community TEXT, pseudonym TEXT,
    PRIMARY KEY (server, community));
CREATE TABLE IF NOT EXISTS commons_list_at (server TEXT, name TEXT, PRIMARY KEY (server, name));
CREATE TABLE IF NOT EXISTS commons_folders (path TEXT PRIMARY KEY, community TEXT, server TEXT, title TEXT,
    keep TEXT, off TEXT DEFAULT '[]', synced REAL);
CREATE TABLE IF NOT EXISTS commons_fits (session TEXT, task TEXT, fits INTEGER, ts REAL, PRIMARY KEY (session, task));
"""
# Columns added after the first version. commons_tasks.server and commons_collections.server: the address of the
# server it came from, NULL for the first server this computer connected to (see connected). commons_tasks.copy_of:
# [address, task] when the server says the task is its copy of a task on another server (a self-hosted server's copy
# of a public task).
# commons_assignments: assignment_id is this computer's own number for the row (two servers number theirs
# independently); server_id is the server's number for it, sent back in reports (NULL in rows written before: then
# assignment_id is the server's number, from the first server). commons_reports.server: where the report goes.
COLUMNS = {"commons_tasks": {"server": "TEXT", "copy_of": "TEXT"}, "commons_collections": {"server": "TEXT"},
           "commons_assignments": {"server": "TEXT", "server_id": "INTEGER"}, "commons_reports": {"server": "TEXT"}}

# Model groups, from the model's name. Open models are grouped by size in billions of parameters.
CLOSED = ("claude", "gpt", "o1", "o3", "o4", "gemini", "grok", "fable", "opus", "sonnet", "haiku")
SIZE_RX = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s*b\b", re.I)


def model_group(model):
    name = (model or "").lower()
    if not name:
        return "unknown"
    if any(re.search(rf"(^|[^a-z]){c}", name) for c in CLOSED):
        return "closed_frontier"
    sizes = [float(x) for x in SIZE_RX.findall(name)]
    if sizes:
        return "small_open" if max(sizes) <= 14 else "large_open"
    return "unknown"


def ensure(con):
    rename_levels(con)
    db.ensure(con, SCHEMA)
    for table, cols in COLUMNS.items():
        have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        for col, decl in cols.items():
            if col not in have:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")


def rename_levels(con):
    """Tables written before the rename (a skill had versions; now a task has skills) take the new names, once."""
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "commons_skills" not in tables or "commons_tasks" in tables:
        return
    steps = ["ALTER TABLE commons_skills RENAME TO commons_tasks",
             "ALTER TABLE commons_tasks RENAME COLUMN category TO area"]
    if "commons_assignments" in tables:
        steps += ["ALTER TABLE commons_assignments RENAME COLUMN skill TO task",
                  "ALTER TABLE commons_assignments RENAME COLUMN version TO skill"]
    for table, col in (("commons_reports", "skill"), ("commons_corrections", "skill"), ("commons_accepted", "skill"),
                       ("commons_collections", "skills")):
        if table in tables:
            steps.append(f"ALTER TABLE {table} RENAME COLUMN {col} TO {col.replace('skill', 'task')}")
    if con.in_transaction:
        con.commit()
    con.execute("BEGIN IMMEDIATE")
    try:
        for step in steps:
            con.execute(step)
        if "commons_assignments" in tables:          # what was installed: its area was called category
            for r in con.execute("SELECT assignment_id, spec FROM commons_assignments").fetchall():
                spec = json.loads(r[1] or "{}")
                if "category" in spec:
                    spec["area"] = spec.pop("category")
                    con.execute("UPDATE commons_assignments SET spec = ? WHERE assignment_id = ?",
                                (json.dumps(spec), r[0]))
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise


def meta(con, key, value=None):
    if value is not None:
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (f"commons:{key}", value))
        return value
    row = con.execute("SELECT value FROM meta WHERE key = ?", (f"commons:{key}",)).fetchone()
    return row["value"] if row else None


def enabled(con):
    ensure(con)
    return con.execute("SELECT 1 FROM commons_tasks LIMIT 1").fetchone() is not None


# ---------- talking to the server ----------

class ServerError(Exception):
    code = None             # the HTTP status when the server answered with an error


class Clash(ServerError):
    """A skill of the person's own already has the task's name in a skills folder: the plugin never writes over it."""


class Lookalike(ServerError):
    """The task looks like one installed here that it is not linked to: with both, the assistant picks between them."""


# ---------- the servers this computer is connected to ----------
# One computer can be connected to several servers: the public site and an organisation's own server. The first one
# it connected to keeps the sign-in it always had (meta url and token, its pseudonyms in commons_pseudonyms); each
# other one has a row in commons_servers. A server is named None for the first one and by its address otherwise,
# and every installed task remembers its server: its skill comes from there and its reports go there, only there.

def norm(url):
    return (url or "").rstrip("/")


def primary(con):
    return os.environ.get("MUSAIN_COMMONS_URL") or meta(con, "url")


def connected(con):
    """[(server, address)] of every server this computer is signed in to, the first one first."""
    out = []
    first = primary(con)
    if first and meta(con, "token"):
        out.append((None, first))
    for r in con.execute("SELECT url FROM commons_servers ORDER BY added, url").fetchall():
        if norm(r["url"]) != norm(first):
            out.append((r["url"], r["url"]))
    return out


def url_of(con, server):
    return primary(con) if server is None else server


def server_named(con, url):
    """The server at this address -> None (the first one) or its address; KeyError when not connected."""
    for server, address in connected(con):
        if norm(address) == norm(url):
            return server
    raise KeyError(url)


def host(url):
    return urllib.parse.urlparse(url or "").hostname or url or "?"


def task_server(con, name):
    r = con.execute("SELECT server FROM commons_tasks WHERE name = ?", (name,)).fetchone()
    return r["server"] if r else None


def call(con, path, body=None, timeout=None, server=None):
    """A request to one server: the first one (server None) or the one at that address."""
    url = url_of(con, server)
    if server is None:
        token = meta(con, "token")
    else:
        r = con.execute("SELECT token FROM commons_servers WHERE url = ?", (server,)).fetchone()
        token = r["token"] if r else None
    if not url:
        raise ServerError("not connected: run `musain commons login <server address>`")
    return request(url, path, body, token, timeout)


def request(url, path, body=None, token=None, timeout=None):
    """GET (no body) or POST to a server, signed in with the token when there is one -> its JSON answer."""
    if db.now() - UNREACHABLE.get(url, float("-inf")) < 60:
        # A session start asks about every installed task: with a site that does not answer, each one waited
        # TIMEOUT seconds and Claude Code waited 32 s for 6 tasks. One wait per minute is enough to know.
        raise ServerError("the server could not be reached a moment ago")
    headers = {"Content-Type": "application/json"} | ({"Authorization": f"Bearer {token}"} if token else {})
    req = urllib.request.Request(url.rstrip("/") + path, data=None if body is None else json.dumps(body).encode(),
                                 headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout or TIMEOUT) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            reason = json.loads(e.read().decode()).get("error")
        except Exception:
            reason = None
        if e.code == 401 and token:
            raise ServerError(f"this computer's sign-in expired or was revoked: run `musain commons login {url}`")
        err = ServerError(reason or f"the server answered {e.code}")
        err.code = e.code
        raise err
    except (urllib.error.URLError, OSError) as e:
        UNREACHABLE[url] = db.now()
        raise ServerError(f"the server could not be reached ({e})")
    except ValueError as e:
        raise ServerError(f"the server's answer could not be read ({e})")


FEATURES_EVERY = 86400   # ask the server what it answers at most once a day


def features(con, every=FEATURES_EVERY, server=None):
    """What the connected server answers (GET /api/version), kept for a day. A community that hosts its own server
    updates it on its own schedule while this plugin updates itself, so the plugin uses a newer call only when the
    server lists it. A server older than this list answers 404: it has none of the newer features. -> a set."""
    now = db.now()
    url = url_of(con, server)
    at = "" if server is None else f"@{server}"
    if meta(con, "features_url" + at) == url and now - float(meta(con, "features_at" + at) or 0) < every:
        return set(json.loads(meta(con, "features" + at) or "[]"))
    try:
        got = call(con, "/api/version", server=server)
        names, version = list(got.get("features") or []), str(got.get("version") or "")
    except ServerError as e:
        if e.code != 404:
            return set(json.loads(meta(con, "features" + at) or "[]"))   # unreachable: keep what we knew
        names, version = [], ""
    meta(con, "features" + at, json.dumps(names))
    meta(con, "server_version" + at, version)
    meta(con, "features_url" + at, url or "")
    meta(con, "features_at" + at, str(now))
    con.commit()
    return set(names)


def has(con, name, server=None):
    return name in features(con, server=server)


def need_feature(con, name, what, server=None):
    if not has(con, name, server):
        v = meta(con, "server_version" + ("" if server is None else f"@{server}"))
        raise ServerError(f"{what} needs a newer server than this one ({'release ' + v if v else 'an older release'}): "
                          "ask its admins to update it")


def known_pseudonym(con, community=PUBLIC, server=None):
    """The pseudonym already made for this community on this server, or None (no network)."""
    ensure(con)
    if server is None:
        row = con.execute("SELECT pseudonym FROM commons_pseudonyms WHERE community = ?", (community,)).fetchone()
    else:
        row = con.execute("SELECT pseudonym FROM commons_pseudonyms_at WHERE server = ? AND community = ?",
                          (server, community)).fetchone()
    return row["pseudonym"] if row else None


def pseudonym(con, community=PUBLIC, server=None):
    """A random name for this user in one community of one server, made here, different in every community."""
    got = known_pseudonym(con, community, server)
    if got:
        return got
    got = call(con, "/api/pseudonym", {"community": community, "pseudonym": secrets.token_hex(8)},
               server=server)["pseudonym"]
    if server is None:
        con.execute("INSERT INTO commons_pseudonyms VALUES (?, ?)", (community, got))
    else:
        con.execute("INSERT INTO commons_pseudonyms_at VALUES (?, ?, ?)", (server, community, got))
    con.commit()
    return got


def task_pseudonym(con, name):
    """The pseudonym an installed task reports under: its community's, on its server."""
    sk = con.execute("SELECT * FROM commons_tasks WHERE name = ?", (name,)).fetchone()
    return known_pseudonym(con, sk["community"], sk["server"]) if sk else None


def login(con, url, out=None, open_browser=True, sleep=None, label=None):
    """Sign this computer in through the browser: the server shows a code, the person confirms it on the
    website, and the plugin collects a token (kept here, in the store, readable by this user only)."""
    import platform
    import time
    import webbrowser
    out = out or sys.stdout
    sleep = sleep or time.sleep
    url = safe_url(url)
    start = request(url, "/api/device/start", {"label": label or f"{platform.node() or 'computer'}"[:60]}, timeout=10)
    verify = start["verify_url"] if start["verify_url"].startswith("http") else url + start["verify_url"]
    print(f"Open {verify}\nand type the code {start['user_code']}. Waiting for you to confirm...",
          file=out, flush=True)
    if open_browser:
        try:
            webbrowser.open(verify)
        except Exception:
            pass
    waited = 0
    while waited < start["expires_in"]:
        sleep(start["interval"])
        waited += start["interval"]
        got = request(url, "/api/device/poll", {"device_code": start["device_code"]}, timeout=10)
        if got["status"] == "approved":
            join(con, url, got["token"])
            return got["account"]
        if got["status"] in ("declined", "expired"):
            raise ServerError("the sign-in was cancelled or expired; run the login command again")
    raise ServerError("no confirmation within 10 minutes; run the login command again")


def safe_url(url):
    """The token travels with every request: only https, or plain http to this computer for tests."""
    url = (url or "").rstrip("/")
    u = urllib.parse.urlparse(url)
    if not (u.scheme == "https" and u.hostname or u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost", "::1")):
        raise ServerError("the address must start with https://")
    return url


def site_address(url):
    """The address a server gives itself (GET /api/version), so that one server reached at two addresses (an old
    one and its new name) is known as one. None when it does not say or cannot be reached."""
    try:
        with urllib.request.urlopen(norm(url) + "/api/version", timeout=TIMEOUT) as r:
            return norm(json.loads(r.read().decode()).get("address")) or None
    except Exception:
        return None


_PLACES = {}


def place(url):
    """One name per server, whatever address reached it: the address it gives itself, else this one."""
    url = norm(url)
    if url not in _PLACES:
        _PLACES[url] = site_address(url) or url
    return _PLACES[url]


def same_server(con, url):
    """The connected server that is the one at this address, under this address or another one. -> server or KeyError"""
    try:
        return server_named(con, url)
    except KeyError:
        pass
    mine = site_address(url)
    if mine:
        for server, address in connected(con):
            if site_address(address) == mine:
                return server
    raise KeyError(url)


def rename_server(con, old, new):
    """A connected server (not the first one) moved to a new address: its tasks, reports and pseudonyms follow."""
    for table in ("commons_tasks", "commons_collections", "commons_assignments", "commons_reports",
                  "commons_pseudonyms_at", "commons_list_at"):
        con.execute(f"UPDATE {table} SET server = ? WHERE server = ?", (new, old))
    con.execute("UPDATE commons_servers SET url = ? WHERE url = ?", (new, old))


def join(con, url, token):
    """Connect to one more server, or sign in again to one already connected (at its address or a new one: the
    server says which address it has). The first server keeps its place; another one is added beside it, so tasks
    from both can be installed. -> the public pseudonym there."""
    ensure(con)
    url = safe_url(url)
    first = primary(con)
    try:
        known = same_server(con, url) if first and meta(con, "token") else None
        found = True
    except KeyError:
        known, found = None, False
    if not first or not meta(con, "token") or (found and known is None):
        meta(con, "url", url)
        meta(con, "token", token)
        server = None
    elif found:
        rename_server(con, known, url)
        con.execute("UPDATE commons_servers SET token = ? WHERE url = ?", (token, url))
        server = url
    else:
        con.execute("INSERT OR REPLACE INTO commons_servers (url, token, added) VALUES (?, ?, COALESCE("
                    "(SELECT added FROM commons_servers WHERE url = ?), ?))", (url, token, url, db.now()))
        server = url
    con.commit()
    return pseudonym(con, server=server)


def logout(con, url):
    """Disconnect from a server: its tasks are removed from this computer, its sign-in and pseudonyms forgotten.
    When it was the first server, the next one takes its place. -> the tasks removed."""
    ensure(con)
    try:
        server = server_named(con, url)
    except KeyError:
        raise ServerError(f"this computer is not connected to {url}")
    gone = [r["name"] for r in con.execute("SELECT name FROM commons_tasks WHERE server IS ?", (server,)).fetchall()]
    for name in gone:
        remove_here(con, name)
    if server is not None:
        con.execute("DELETE FROM commons_servers WHERE url = ?", (server,))
        con.execute("DELETE FROM commons_pseudonyms_at WHERE server = ?", (server,))
        con.execute("DELETE FROM commons_list_at WHERE server = ?", (server,))
    else:
        con.execute("DELETE FROM commons_pseudonyms")
        con.execute("DELETE FROM commons_list")
        con.execute("DELETE FROM meta WHERE key IN ('commons:url', 'commons:token')")
        nxt = con.execute("SELECT * FROM commons_servers ORDER BY added, url LIMIT 1").fetchone()
        if nxt:                                       # the next server becomes the first one
            meta(con, "url", nxt["url"])
            meta(con, "token", nxt["token"])
            con.execute("UPDATE commons_tasks SET server = NULL WHERE server = ?", (nxt["url"],))
            con.execute("UPDATE commons_collections SET server = NULL WHERE server = ?", (nxt["url"],))
            con.execute("INSERT OR REPLACE INTO commons_pseudonyms SELECT community, pseudonym FROM "
                        "commons_pseudonyms_at WHERE server = ?", (nxt["url"],))
            con.execute("INSERT OR IGNORE INTO commons_list SELECT name FROM commons_list_at WHERE server = ?",
                        (nxt["url"],))
            for t in ("commons_servers", "commons_pseudonyms_at", "commons_list_at"):
                con.execute(f"DELETE FROM {t} WHERE {'url' if t == 'commons_servers' else 'server'} = ?",
                            (nxt["url"],))
    con.commit()
    return gone


# ---------- installed tasks and their current skill ----------

FRONT_RX = re.compile(r"\A---\n.*?\n---\n", re.S)
SKILL_NAME_RX = re.compile(r"[a-z0-9][a-z0-9-]{1,59}")


def skill_dirs(home=None):
    """The skills folders to write an installed task into, for the tools present on this computer. Codex, Cursor,
    Copilot and Gemini CLI all read ~/.agents/skills; Claude Code reads ~/.claude/skills (Cursor also reads it:
    it may list the skill twice).
    MUSAIN_SKILL_DIRS (folders separated by the path separator) replaces the choice."""
    given = os.environ.get("MUSAIN_SKILL_DIRS")
    if given:
        return [Path(p).expanduser() for p in given.split(os.pathsep) if p]
    home = Path(home or Path.home())
    out = []
    if (home / ".claude").exists():
        out.append(home / ".claude" / "skills")
    if any((home / h).exists() for h in (".codex", ".cursor", ".copilot", ".gemini", ".agents")):
        out.append(home / ".agents" / "skills")
    return out or [home / ".claude" / "skills"]


def folders_of(sk):
    raw = sk["folder"] or ""
    try:
        got = json.loads(raw)
        return [Path(f) for f in (got if isinstance(got, list) else [got])]
    except ValueError:
        return [Path(raw)] if raw else []


MANIFEST = ".musain-files"     # in each installed folder: the files the plugin wrote there, to remove later
OLD_MANIFEST = ".commonplace-files"   # the same, written before the project was renamed


def _renamed(folder):
    """A folder installed under the old name: give its list of written files the new name."""
    try:
        old, new = Path(folder) / OLD_MANIFEST, Path(folder) / MANIFEST
        if old.exists() and not new.exists():
            old.rename(new)
    except OSError:
        pass


def write_task(con, name):
    """Write the current skill of an installed item into its folder (one per tool's skills folder): the main
    text as SKILL.md, under a header the plugin owns, and the skill's other files beside it. Files of an
    earlier skill that this one no longer has are removed. -> the first folder.

    The header holds only the name and the description, both written by the plugin. The skill's list of
    tools is NOT written as allowed-tools: that line lets the assistant use those tools without asking the
    person, and the list comes from whoever wrote the skill. The assistant asks as usual."""
    sk = con.execute("SELECT * FROM commons_tasks WHERE name = ?", (name,)).fetchone()
    a = current(con, name)
    if not sk or not a or not SKILL_NAME_RX.fullmatch(name):
        return None
    spec = json.loads(a["spec"] or "{}")
    if holder(con, name, a) != name:
        for folder in folders_of(sk):                    # the same skill is installed once, in the other folder
            hide_folder(folder)
        return None
    key = spec.get("kind") or kinds.DEFAULT
    files = spec.get("files") or {}
    if key not in kinds.KINDS or kinds.check_files(key, files):
        return None                       # never trust the server with paths: the same rules as at upload
    description = " ".join(str(sk["description"] or "").split())[:1024]
    head = f"---\nname: {name}\ndescription: {json.dumps(description)}\n"   # a quoted string, whatever it holds
    main = head + "---\n\n" + FRONT_RX.sub("", a["text"]).strip() + "\n"
    folders = folders_of(sk)
    for folder in folders:
        INSTALLERS.get(key, write_folder)(folder, main, files)
    return folders[0] if folders else None


def holder(con, name, a):
    """The installed task whose folder holds this task's skill: the linked task that drew it, when it is installed
    here and has the same skill now; otherwise this task itself. Linked tasks (a lab's copy of its institute's task)
    share one draw, so the person's assistant gets the skill once and one session counts for both."""
    by = json.loads(a["spec"] or "{}").get("drawn_by") or name
    if by == name or not con.execute("SELECT 1 FROM commons_tasks WHERE name = ?", (by,)).fetchone():
        return name
    other = current(con, by, a["start"])
    return by if other and other["skill"] == a["skill"] else name


def hide_folder(folder):
    """Remove what the plugin wrote in a folder (its files, SKILL.md, its list), keeping what the person added."""
    remove_written(folder)
    for f in (kinds.MAIN, MANIFEST):
        try:
            (Path(folder) / f).unlink()
        except OSError:
            pass
    try:
        Path(folder).rmdir()
    except OSError:
        pass


def write_folder(folder, main, files):
    """The installer of every kind for now: a folder in a tool's skills folder."""
    folder.mkdir(parents=True, exist_ok=True)
    remove_written(folder, keep=set(files))
    for path, text in files.items():
        target = folder / path
        if folder.resolve() not in target.resolve().parents:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    (folder / kinds.MAIN).write_text(main)
    (folder / MANIFEST).write_text(json.dumps(sorted(files)))


def remove_written(folder, keep=()):
    """Remove the files the plugin wrote in this folder (those listed in its manifest), except keep, and the
    folders they leave empty. Files the person added themselves stay."""
    try:
        _renamed(folder)
        written = json.loads((folder / MANIFEST).read_text())
    except (OSError, ValueError):
        written = []
    for path in written:
        if path in keep or not isinstance(path, str) or not kinds.PATH_RX.fullmatch(path) or ".." in path:
            continue
        target = folder / path
        if target.is_file():
            target.unlink()
        for parent in target.parents:
            if parent == folder or folder not in parent.parents:
                break
            try:
                parent.rmdir()            # only when empty
            except OSError:
                break


# kind -> installer(folder, main text, files). A kind delivered elsewhere than a skills folder gets its own.
INSTALLERS = {}


def sk_community(con, name):
    r = con.execute("SELECT community FROM commons_tasks WHERE name = ?", (name,)).fetchone()
    return r["community"] if r else PUBLIC


def last_model(con):
    row = con.execute("SELECT data FROM session_log WHERE kind = 'model' ORDER BY id DESC LIMIT 1").fetchone()
    return json.loads(row["data"]).get("model") if row else None


def current(con, name, at=None):
    """The skill this task has at that time, from the server it is installed from."""
    t = (db.now() if at is None else at) + CLOCK_SLACK
    return con.execute("SELECT * FROM commons_assignments WHERE task = ? AND server IS ? AND start <= ? "
                       "ORDER BY assignment_id DESC LIMIT 1", (name, task_server(con, name), t)).fetchone()


def server_id(a):
    """The server's own number for an assignment row."""
    return a["server_id"] if a["server_id"] is not None else a["assignment_id"]


CHECK_EVERY = 3600      # at a session start, ask the server again after this long even within a period


def refresh(con, name, at=None, force=False, check=False):
    """Ask the server for this period's skill when the stored one has ended (or now, with force: a linked task
    was just installed and may now draw for this one). check (a session start): also ask when the server was last
    asked over an hour ago, so a pick, a serving change or a removed skill on the site arrives within the hour;
    the server keeps the same skill when nothing changed. Without a network the stored skill stays.
    -> the assignment row, or None when there never was one."""
    ensure(con)
    t = db.now() if at is None else at
    cur = current(con, name, t)
    asked = float(meta(con, f"asked:{name}") or 0)
    if cur and cur["end"] > t and not force and not (check and t - asked >= CHECK_EVERY):
        return cur
    sk = con.execute("SELECT * FROM commons_tasks WHERE name = ?", (name,)).fetchone()
    if sk is None:
        return cur
    try:
        a = call(con, "/api/assign", {"pseudonym": pseudonym(con, sk["community"], sk["server"]), "task": name,
                                      "model_group": model_group(last_model(con))}, server=sk["server"])
    except ServerError:
        return cur
    meta(con, f"asked:{name}", str(t))
    spec = {"metrics": a["metrics"], "primary": a["primary"], "corrections": a["corrections"], "tools": a["tools"],
            "area": a["area"], "metric_defs": a.get("metric_defs") or [],
            "kind": a.get("kind") or kinds.DEFAULT, "files": a.get("files") or {},   # what is installed, beside text
            "drawn_by": a.get("drawn_by") or name,    # a linked task that drew this skill for both (server graph.py)
            "linked": a.get("linked") or [], "conflict": a.get("conflict") or [],
            "uses": a.get("uses") or [],             # the other tasks this skill uses (server workflows.py)
            "auto": bool(a.get("auto"))}             # the member chose automatic on the site: reports go out by themselves
    if spec["conflict"] and spec["conflict"] != (json.loads(cur["spec"] or "{}").get("conflict") if cur else None):
        con.execute("INSERT INTO commons_notices (text) VALUES (?)",
                    (f"You have the task {name} from communities that are not inside one another "
                     f"({', '.join(spec['conflict'])}). You keep the skill you have now; the others do not draw for "
                     f"it. To take part in one community's comparison only, remove the others' copies with "
                     f"`musain commons uninstall <name>`.",))
    changed = bool(cur) and cur["skill"] != a["skill"]
    if cur and is_accepted(con, name, json.loads(cur["spec"])) and not is_accepted(con, name, spec):
        con.execute("INSERT INTO commons_notices (text) VALUES (?)",
                    (f"The area of the task {name} changed what it counts. Nothing is counted for it until you "
                     f"read the new list and accept it: `musain commons accept {name}`.",))
    same = cur is not None and server_id(cur) == a["assignment_id"]
    srv = sk["server"]
    con.execute("DELETE FROM commons_assignments WHERE server IS ? AND COALESCE(server_id, assignment_id) = ?",
                (srv, a["assignment_id"]))
    con.execute("INSERT INTO commons_assignments (task, skill, chance, start, end, text, note, spec, previous, noticed,"
                " server, server_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (name, a["skill"], a["chance"], a["start"], a["end"], a["text"], a["note"],
                 json.dumps(spec), cur["skill"] if cur else None,
                 cur["noticed"] if same else 0 if changed else 1, srv, a["assignment_id"]))
    con.commit()
    write_task(con, name)
    return current(con, name, t)


# ---------- what an area counts, accepted by the member before anything is counted ----------
# An area's metrics are chosen by its designers (any community admin) and are computed on the member's own
# conversations, commands and file names. Only numbers leave the computer, but a well-chosen phrase turns a
# number into an answer ("did this person write X?"). So nothing is counted for a task until the member has
# read what its area counts and accepted it here, and a change to that list stops the counting until they
# accept again.

def counting_hash(spec):
    what = {"metrics": spec.get("metrics") or [], "metric_defs": spec.get("metric_defs") or [],
            "corrections": spec.get("corrections") or []}
    return hashlib.sha256(json.dumps(what, sort_keys=True).encode()).hexdigest()


def is_accepted(con, name, spec):
    return con.execute("SELECT 1 FROM commons_accepted WHERE task = ? AND spec_hash = ?",
                       (name, counting_hash(spec))).fetchone() is not None


def counted(con, name):
    """Lines saying, in plain words, what the area of this installed task counts. None if not installed."""
    from . import metricspec
    a = current(con, name)
    if a is None:
        return None
    spec = json.loads(a["spec"])
    defs = {d["name"]: d for d in spec.get("metric_defs") or []}
    lines = [f"- {defs[m]['label']}: {metricspec.describe(defs[m])}" if m in defs else f"- {m.replace('_', ' ')}"
             for m in spec.get("metrics") or []]
    kinds = spec.get("corrections") or []
    if kinds:
        lines.append("- Corrections you make, sorted into: " + "; ".join(k["text"] for k in kinds)
                     + " (only if you turn sorting on)")
    return lines


def accept(con, name):
    a = current(con, name)
    if a is None:
        raise ServerError(f"the task {name} is not installed here")
    con.execute("INSERT OR IGNORE INTO commons_accepted VALUES (?,?,?)",
                (name, counting_hash(json.loads(a["spec"])), db.now()))
    con.commit()


def find_task(con, name, server="any"):
    """The listing of a task, and its server: on the server given, else on every connected server. A task of
    this name on two servers is one task only when one is the other's copy; the copy then wins (the narrower
    community serves it). -> (server, listing)"""
    places = connected(con) if server == "any" else [(server, url_of(con, server))]
    if not places:
        raise ServerError("not connected: run `musain commons login <server address>`")
    found, failed = [], None
    for srv, url in places:
        try:
            listed = {t["name"]: t for t in call(con, "/api/tasks", server=srv)["tasks"]}
        except ServerError as e:
            failed = e
            continue
        if name in listed:
            found.append((srv, url, listed[name]))
    if not found:
        if failed and len(places) == 1:
            raise failed
        raise ServerError(f"no task named {name} that you can see")
    if len(found) > 1:
        copies = [f for f in found if any(copy_of(f[2]) and (place(copy_of(f[2])[0]), copy_of(f[2])[1]) ==
                                          (place(o[1]), name) for o in found if o is not f)]
        if len(copies) != 1:
            raise ServerError(f"there is a task named {name} on " + " and on ".join(host(f[1]) for f in found)
                              + ", and they are not linked: say which one with --server <address>")
        found = copies
    return found[0][0], found[0][2]


def copy_of(listing):
    """(address, task) of the task this listing is a copy of, from what its server says, or None."""
    c = listing.get("copy_of") if isinstance(listing, dict) else None
    if isinstance(c, dict) and c.get("server") and c.get("task"):
        return norm(c["server"]), c["task"]
    if isinstance(c, (list, tuple)) and len(c) == 2:
        return norm(c[0]), c[1]
    return None


def installed_copy_of(row):
    return tuple(json.loads(row["copy_of"])) if row["copy_of"] else None


WORD_RX = re.compile(r"[a-z]{4,}")
COMMON_WORDS = set("""when with that this your user users asks asked from into about them they what which task tasks
skill skills using used uses have will should would their there these those other when where while help""".split())


def words(name, description):
    return {w.rstrip("s") for w in WORD_RX.findall(f"{name.replace('-', ' ')} {description or ''}".lower())
            if w not in COMMON_WORDS}


def alike(a, b):
    """Two tasks a person would mistake for one another: most words of the shorter name and description shared."""
    common = a & b
    return len(common) >= 3 and len(common) >= 0.6 * min(len(a), len(b))


def standing(con, server, name, listing):
    """How a task from this server stands against the tasks installed here. -> (action, other installed task):
    ("install", None); ("replace", R) when it is the copy of R, so it serves in R's place; ("covered", R) when R is
    its copy and already serves it; ("refuse", reason); ("lookalike", R) when it is not linked to R but looks like it."""
    url = norm(url_of(con, server))
    mine = copy_of(listing)
    mine = (place(mine[0]), mine[1]) if mine else None
    for r in con.execute("SELECT * FROM commons_tasks").fetchall():
        if r["name"] == name and r["server"] == server:
            return "install", None                              # the same task again
        theirs = installed_copy_of(r)
        theirs = (place(theirs[0]), theirs[1]) if theirs else None
        if mine == (place(url_of(con, r["server"])), r["name"]):
            return "replace", r["name"]
        if theirs == (place(url), name):
            return "covered", r["name"]
        if mine and theirs == mine:
            return "refuse", (f"{name} on {host(url)} and {r['name']}, installed from {host(url_of(con, r['server']))}, "
                              f"are two copies of the same task. You keep the one you installed first; uninstall it "
                              f"first to take part in the other community's comparison instead")
        if r["name"] == name:
            return "refuse", (f"you already have a task named {name} from {host(url_of(con, r['server']))}, and the one "
                              f"on {host(url)} is a different task, not linked to it. Two skills with one name would "
                              f"overwrite each other, so it was not installed. Uninstall the other one first, or ask "
                              f"the admins of one to make it a copy of the other")
    new = words(name, listing.get("description"))
    for r in con.execute("SELECT * FROM commons_tasks ORDER BY name").fetchall():
        a = current(con, r["name"])
        linked = json.loads(a["spec"] or "{}").get("linked") or [] if a else []
        if r["server"] == server and name in linked:
            continue                                    # linked on the same server: one draw serves both
        if alike(new, words(r["name"], r["description"])):
            return "lookalike", r["name"]
    return "install", None


def install(con, name, skills_dir=None, accept_counting=True, server="any", lookalikes="ask"):
    """Install a task from the commons: fetch the skill the server drew and write it as SKILL.md.
    accept_counting: the person has read what the area counts (see counted) and agreed.
    server: where the task is ("any": every connected server). lookalikes: when the task looks like one installed
    here without being linked to it, "ask" raises Lookalike (the command asks the person), "note" installs it and
    says so in a notice, "ignore" installs it. -> the folder(s), or None when a copy installed here serves it."""
    ensure(con)
    server, s = find_task(con, name, server)
    how, other = standing(con, server, name, s)
    if how == "covered":
        return None
    if how == "refuse":
        raise Clash(other)
    lookalike_note = None
    if how == "lookalike":
        said = (f"{name} looks like {other}, which you already have, but the two are not linked. With both installed, "
                f"your assistant picks between them each time, and you cannot tell in advance which one it uses")
        if lookalikes == "ask":
            raise Lookalike(said)
        if lookalikes == "note":
            lookalike_note = said + ". To keep one, run `musain commons uninstall <name>` for the other."
    if how == "replace":
        remove_here(con, other)                         # the copy serves in its place; the site's list keeps it
    community = s["label"].split(":", 1)[1] if s["label"].startswith("community:") else PUBLIC
    folders = [Path(skills_dir) / name] if skills_dir else [d / name for d in skill_dirs()]
    for folder in folders:
        _renamed(folder)
        if (folder / kinds.MAIN).exists() and not (folder / MANIFEST).exists():
            raise Clash(f"you already have a skill named {name} in {folder}, which the plugin did not write. "
                        f"It was left as it is and {name} was not installed. Rename your folder (and the name: line "
                        f"of its SKILL.md) to install both")
    description = " ".join((s.get("description") or f"Use for {s['area']}.").split())
    up = copy_of(s)
    con.execute("INSERT OR REPLACE INTO commons_tasks (name, community, area, folder, ts, description, server, copy_of)"
                " VALUES (?,?,?,?,?,?,?,?)", (name, community, s["area"], json.dumps([str(f) for f in folders]),
                                              db.now(), description, server, json.dumps(up) if up else None))
    con.commit()
    tell_list(con, name, True)            # first, so that the server knows it when it decides which task draws
    a = refresh(con, name)
    if a is None:
        con.execute("DELETE FROM commons_tasks WHERE name = ?", (name,))
        con.commit()
        tell_list(con, name, False, server)
        raise ServerError("the server gave no skill for this task")
    write_task(con, name)
    if lookalike_note:
        con.execute("INSERT INTO commons_notices (text) VALUES (?)", (lookalike_note,))
        con.commit()
    if accept_counting:
        accept(con, name)
    spec = json.loads(a["spec"] or "{}")
    for other in spec.get("linked") or []:
        if con.execute("SELECT 1 FROM commons_tasks WHERE name = ?", (other,)).fetchone():
            refresh(con, other, force=True)   # a linked task installed here now gets this one's draw, or draws for it
    for used in spec.get("uses") or []:       # a skill brings the other tasks it uses, from its server
        if not con.execute("SELECT 1 FROM commons_tasks WHERE name = ?", (used,)).fetchone():
            try:
                install(con, used, skills_dir, accept_counting, server=server, lookalikes="note")
            except (Clash, ServerError) as why:
                con.execute("INSERT INTO commons_notices (text) VALUES (?)",
                            (f"The task {name} uses the task {used}, which was not installed: {why}.",))
                con.commit()
    return folders[0] if len(folders) == 1 else folders


def read_folder(folder):
    """A folder on this computer as an item to publish: its SKILL.md (front matter gives the name and the
    description) and every other text file under it. -> dict for /api/upload, without area, kind or label."""
    folder = Path(folder).expanduser()
    main = folder / kinds.MAIN
    if not main.is_file():
        raise ServerError(f"{main} not found: an item to publish is a folder with a {kinds.MAIN}")
    text = main.read_text()
    front = FRONT_RX.match(text)
    fields = {}
    for line in (front.group(0).splitlines()[1:-1] if front else []):
        key, _, value = line.partition(":")
        fields[key.strip()] = value.strip().strip('"\'')
    files = {}
    for p in sorted(folder.rglob("*")):
        rel = p.relative_to(folder).as_posix()
        if p.is_dir() or rel in (kinds.MAIN, MANIFEST) or any(part.startswith(".") for part in rel.split("/")):
            continue
        try:
            files[rel] = p.read_text()
        except UnicodeDecodeError:
            raise ServerError(f"{rel} is not a text file; only text files can be published for now")
    out = {"name": fields.get("name") or folder.name, "description": fields.get("description", ""),
           "language": fields.get("language") or None, "text": FRONT_RX.sub("", text).strip(), "files": files}
    if "uses" in fields:      # other tasks it uses: `uses: task-a, task-b@3f2a` (task@skill = the author's recommended skill)
        out["uses"] = [x.strip() for x in fields["uses"].strip("[]").split(",") if x.strip()]
    return out


def publish(con, folder, area=None, kind=None, community=None, note="", language=None, anonymous=False, server=None):
    """Publish a folder as a new task (area given) or as a new skill of the task with its name. A new task
    needs its language: --language, or `language:` in the SKILL.md front matter (an ISO 639-1 code).
    anonymous: the site shows "a member" in place of your name as this skill's author."""
    item = read_folder(folder)
    body = dict(item, note=note, area=area, kind=kind, language=language or item.pop("language", None),
                label=f"community:{community}" if community else (PUBLIC if area else None), anonymous=anonymous)
    return call(con, "/api/upload", body, timeout=20, server=server)


def install_collection(con, name, accept_counting=True, server="any"):
    """Install every task of a collection, and remember it so tasks added later arrive too. -> the new ones."""
    ensure(con)
    got, where, last = None, None, ServerError("not connected: run `musain commons login <server address>`")
    for srv, _ in (connected(con) if server == "any" else [(server, None)]):
        try:
            got, where = call(con, f"/api/collection/{name}", server=srv), srv
            break
        except ServerError as e:
            if server != "any" or len(connected(con)) == 1:
                raise
            last = e
    if got is None:
        raise last
    have = {r["name"] for r in con.execute("SELECT name FROM commons_tasks")}
    new = []
    for task in got["tasks"]:
        if task not in have:
            if install(con, task, accept_counting=accept_counting, server=where, lookalikes="note") is not None:
                new.append(task)
    con.execute("INSERT OR REPLACE INTO commons_collections (name, tasks, synced, server) VALUES (?,?,?,?)",
                (name, json.dumps(got["tasks"]), db.now(), where))
    con.commit()
    return new


def sync_collections(con, every=86400):
    """At a session start, at most once a day: install the tasks added to the collections installed here."""
    for c in con.execute("SELECT * FROM commons_collections WHERE synced < ?", (db.now() - every,)).fetchall():
        try:
            for task in install_collection(con, c["name"], accept_counting=False, server=c["server"]):
                con.execute("INSERT INTO commons_notices (text) VALUES (?)",
                            (f"The collection {c['name']} has a new task, now installed: {task}. Nothing is "
                             f"counted for it until you run `musain commons accept {task}`.",))
            con.commit()
        except ServerError:
            pass


def uninstall_collection(con, name):
    """Remove the collection, and its tasks that no other installed collection holds."""
    ensure(con)
    row = con.execute("SELECT tasks FROM commons_collections WHERE name = ?", (name,)).fetchone()
    if not row:
        raise ServerError(f"the collection {name} is not installed here")
    con.execute("DELETE FROM commons_collections WHERE name = ?", (name,))
    kept = set()
    for other in con.execute("SELECT tasks FROM commons_collections").fetchall():
        kept |= set(json.loads(other["tasks"]))
    gone = [s for s in json.loads(row["tasks"]) if s not in kept]
    for s in gone:
        uninstall(con, s)
    con.commit()
    return gone


def remove_here(con, name):
    """Take an installed task off this computer only (its server's list keeps it)."""
    row = con.execute("SELECT folder FROM commons_tasks WHERE name = ?", (name,)).fetchone()
    for folder in folders_of(row) if row else []:
        hide_folder(folder)               # the folder itself goes only when nothing else is left in it
    con.execute("DELETE FROM commons_tasks WHERE name = ?", (name,))
    con.commit()
    for r in con.execute("SELECT name FROM commons_tasks").fetchall():
        write_task(con, r["name"])        # a linked task whose skill this one held gets its own folder back


def uninstall(con, name):
    ensure(con)
    server = task_server(con, name)
    remove_here(con, name)
    tell_list(con, name, False, server)


def tell_list(con, name, on, server="installed"):
    """Keep the member's list on the site in step with this computer, so the site shows what is installed.
    Best effort: offline, the next sync_list puts it right."""
    server = task_server(con, name) if server == "installed" else server
    if server is None:
        q = ("INSERT OR IGNORE INTO commons_list (name) VALUES (?)" if on else "DELETE FROM commons_list WHERE name = ?")
        con.execute(q, (name,))
    else:
        q = ("INSERT OR IGNORE INTO commons_list_at (server, name) VALUES (?, ?)" if on else
             "DELETE FROM commons_list_at WHERE server = ? AND name = ?")
        con.execute(q, (server, name))
    con.commit()
    try:
        call(con, "/api/my-list", {"task": name, "on": on}, server=server)
    except ServerError:
        pass


def sync_list(con, every=60):
    """At a session start, for each connected server: install what the member added on its site, remove what
    they took off it. Only items this computer once saw on the list are removed, so a task installed here while
    offline stays (and is added to the list). -> the notices it wrote."""
    ensure(con)
    notices = []
    for server, url in connected(con):
        notices += _sync_list_of(con, server, url, every)
    return notices


def _sync_list_of(con, server, url, every):
    at = "" if server is None else f"@{server}"
    last = float(meta(con, "list_synced" + at) or 0)
    if db.now() - last < every:
        return []
    try:
        wanted = set(call(con, "/api/my-list", server=server)["tasks"])
    except ServerError:
        return []
    meta(con, "list_synced" + at, str(db.now()))
    if server is None:
        seen = {r["name"] for r in con.execute("SELECT name FROM commons_list")}
    else:
        seen = {r["name"] for r in con.execute("SELECT name FROM commons_list_at WHERE server = ?", (server,))}
    here = {r["name"] for r in con.execute("SELECT name FROM commons_tasks WHERE server IS ?", (server,))}
    covered = {c[1] for c in (installed_copy_of(r) for r in con.execute("SELECT * FROM commons_tasks").fetchall())
               if c and place(c[0]) == place(url)}        # served here by another server's copy of it
    notices = []
    for name in sorted(wanted & covered - here):
        here.add(name)
        wanted.discard(name)                               # kept on the site's list, never installed twice
        seen.discard(name)
    for name in sorted(here - wanted - seen - covered):  # installed here, never on the list: put it there
        tell_list(con, name, True)
        wanted.add(name)
    for name in sorted((seen - wanted) & here - covered):
        uninstall(con, name)
        notices.append(f"Removed {name}, as you asked on the commons site.")
    for name in sorted(wanted - here):
        try:
            if install(con, name, accept_counting=True, server=server, lookalikes="note") is None:
                continue                                   # another server's copy serves it
            notices.append(f"Added {name}, as you asked on the commons site. Read it with "
                           f"`musain commons use {name}`.")
        except Clash as clash:
            if not meta(con, f"clash:{name}{at}"):          # say it once, not at every session start
                meta(con, f"clash:{name}{at}", "1")
                notices.append(f"Not added: {clash}.")
        except ServerError:
            continue
    if server is None:
        con.execute("DELETE FROM commons_list")
        con.executemany("INSERT OR IGNORE INTO commons_list (name) VALUES (?)", [(n,) for n in wanted])
    else:
        con.execute("DELETE FROM commons_list_at WHERE server = ?", (server,))
        con.executemany("INSERT OR IGNORE INTO commons_list_at (server, name) VALUES (?, ?)",
                        [(server, n) for n in wanted])
    for text in notices:
        con.execute("INSERT INTO commons_notices (text) VALUES (?)", (text,))
    con.commit()
    return notices


def sync_waiting(con, every=60, remind=86400):
    """At a session start, for an admin: say how many tasks and skills wait for their review on each site. Said
    when something new arrived since they were last told, and once a day while anything waits. -> the last notice
    or None. Members who administer nothing get an empty list from the server and hear nothing."""
    ensure(con)
    said = None
    for server, url in connected(con):
        said = _sync_waiting_of(con, server, url, every, remind) or said
    return said


def _sync_waiting_of(con, server, url, every, remind):
    at = "" if server is None else f"@{server}"
    now = db.now()
    if now - float(meta(con, "waiting_checked" + at) or 0) < every:
        return None
    try:
        if not has(con, "waiting", server):
            return None
        got = call(con, "/api/waiting", server=server)
    except ServerError:
        return None
    meta(con, "waiting_checked" + at, str(now))
    items = sorted(f"{x['task']}/{x.get('skill') or ''}" for x in got.get("review") or [])
    told = set(json.loads(meta(con, "waiting_told" + at) or "[]"))
    fresh = [i for i in items if i not in told]
    if not items or (not fresh and now - float(meta(con, "waiting_told_at" + at) or 0) < remind):
        meta(con, "waiting_told" + at, json.dumps(items))
        con.commit()
        return None
    n, tasks = len(items), sorted({i.split("/")[0] for i in items})
    text = (f"{n} task{'s or skills' if n != 1 else ' or skill'} wait{'' if n != 1 else 's'} for your review on the "
            f"commons site ({', '.join(tasks[:5])}{', ...' if len(tasks) > 5 else ''}): {url.rstrip('/')}/review. "
            "Try a skill's programs first with `musain commons review <task>`.")
    meta(con, "waiting_told" + at, json.dumps(items))
    meta(con, "waiting_told_at" + at, str(now))
    con.execute("INSERT INTO commons_notices (text) VALUES (?)", (text,))
    con.commit()
    return text


def use(con, name, out=None):
    """Print the skill this user has now (for a person to read; the assistant reads SKILL.md)."""
    out = out or sys.stdout
    a = refresh(con, name)
    if a is None:
        print("No skill of this task is stored on this computer.", file=out)
        return 1
    print(a["text"], file=out)
    return 0


def notices(con):
    """One line per installed task whose skill changed since the user was last told."""
    ensure(con)
    out = [r["text"] for r in con.execute("SELECT text FROM commons_notices ORDER BY id").fetchall()]
    con.execute("DELETE FROM commons_notices")
    waiting = con.execute("SELECT COUNT(*) FROM commons_sentences WHERE status = 'waiting'").fetchone()[0]
    if waiting:
        out.append(f"{waiting} generic sentence{'s' if waiting != 1 else ''} written from your corrections "
                   f"{'are' if waiting != 1 else 'is'} waiting for your approval before being shared: "
                   "`musain commons sentences`.")
    for a in con.execute("SELECT * FROM commons_assignments WHERE noticed = 0").fetchall():
        what = f": {a['note']}" if a["note"] else ""
        out.append(f"The task {a['task']} changed to skill {a['skill'][:6]} for the coming week{what}. "
                   f"Read it with `musain commons use {a['task']}`; remove it with "
                   f"`musain commons uninstall {a['task']}`.")
        con.execute("UPDATE commons_assignments SET noticed = 1 WHERE assignment_id = ?", (a["assignment_id"],))
    con.commit()
    return out


# ---------- the full session log (this computer only) ----------

def on_record(con, record):
    """Called by the core for every record. Does nothing until a commons task is installed, except that a
    computer connected to a commons syncs the member's list (what they added or removed on the site)."""
    if record["kind"] == "session_start":
        sync_list(con)
        sync_folders(con)
        sync_waiting(con)
    if record["kind"] == "session_end" and meta(con, "token") and backup.due(con, db.now()):
        backup_in_background()
    if not enabled(con):
        return
    kind, sid = record["kind"], record.get("session")
    keep = None
    if kind == "session_start":
        keep = {"tool": record["tool"], "source": record.get("source"), "cwd": record.get("cwd")}   # never sent
        for s in con.execute("SELECT name FROM commons_tasks").fetchall():
            refresh(con, s["name"], check=True)
        sync_collections(con)
    elif kind == "prompt":
        keep = {"text": record.get("text") or ""}
        typed = typed_task(con, keep["text"])
        if typed:       # Claude Code runs a typed /name without a Skill call: count it as loaded here
            con.execute("INSERT INTO session_log (ts, session, kind, data) VALUES (?,?,?,?)",
                        (record["ts"], sid, "skill", json.dumps({"skill": typed, "typed": True})))
    elif kind == "turn_end":
        keep = {"text": record.get("text") or ""}
    elif kind == "skill":
        keep = {"skill": record.get("skill") or record.get("name"), "version": record.get("version")}
    elif kind == "shell":
        output = record.get("output") or ""
        keep = {"command": record.get("command") or "", "output": output[:SHELL_KEEP],
                "exit_code": record.get("exit_code")}
    elif kind == "tool":
        keep = {"name": record.get("name") or "unknown", "path": record.get("path"), "edit": bool(record.get("edit"))}
    elif kind == "session_end":
        keep = {}
    if keep is not None:
        con.execute("INSERT INTO session_log (ts, session, kind, data) VALUES (?,?,?,?)",
                    (record["ts"], sid, kind, json.dumps(keep)))
    if record.get("model"):
        last = con.execute("SELECT data FROM session_log WHERE session = ? AND kind = 'model' ORDER BY id DESC LIMIT 1",
                           (sid,)).fetchone()
        if not last or json.loads(last["data"]).get("model") != record["model"]:
            con.execute("INSERT INTO session_log (ts, session, kind, data) VALUES (?,?,?,?)",
                        (record["ts"], sid, "model", json.dumps({"model": record["model"]})))
    con.commit()
    if kind == "session_end":
        con.execute("DELETE FROM session_log WHERE ts < ?", (db.now() - LOG_DAYS * 86400,))
        con.commit()
    if kind in ("session_start", "session_end"):
        build_recent(con)
        if db.setting(con, "auto_send_reports"):
            send(con)
        elif automatic_tasks(con):
            send(con, only=automatic_tasks(con))
        if kind == "session_end" and db.setting(con, "sort_corrections"):
            sort_in_background(sid)


TYPED_RX = re.compile(r"\s*/(?:[A-Za-z0-9_.-]+:)?([a-z0-9][a-z0-9-]*)(?=\s|$)")


def typed_task(con, text):
    """The installed task that a request starting with `/name` (or `/plugin:name`) runs, or None."""
    m = TYPED_RX.match(text or "")
    if m and con.execute("SELECT 1 FROM commons_tasks WHERE name = ?", (m.group(1),)).fetchone():
        return m.group(1)
    return None


def build_recent(con):
    """At a session start or end: rebuild only the sessions logged since the last build, and everything once a
    day (an area's list accepted, a pack added). Rebuilding 14 days of sessions at every hook was most of its time."""
    upto = con.execute("SELECT MAX(id) FROM session_log").fetchone()[0] or 0
    full = db.now() - float(meta(con, "full_build") or 0) >= 86400
    build_reports(con, after_id=0 if full else int(meta(con, "built_upto") or 0))
    meta(con, "built_upto", str(upto))
    if full:
        meta(con, "full_build", str(db.now()))
    con.commit()


def log(con, session):
    return [{"ts": r["ts"], "kind": r["kind"], **json.loads(r["data"])} for r in con.execute(
        "SELECT * FROM session_log WHERE session = ? ORDER BY id", (session,))]


# ---------- metrics and reports ----------

def core_metrics(events, since):
    """Metrics any area can ask for, counted after the task was first in use in the session."""
    after = [e for e in events if e["ts"] >= since]
    return {"prompts_after": sum(e["kind"] == "prompt" for e in after),
            "turns_after": sum(e["kind"] == "turn_end" for e in after),
            "shell_errors_after": sum(e["kind"] == "shell" and e.get("exit_code") not in (0, None) for e in after)}


def session_metrics(con, session, since, area, packs, defs=None, corrections=None):
    """Core metrics, the area's designed metrics (metricspec), and those of installed packs: a pack's
    metrics.py may define session_metrics(con, events, since, area) -> {name: number}."""
    events = log(con, session)
    out = core_metrics(events, since)
    if defs:
        from . import metricspec
        try:
            out.update(metricspec.compute(defs, events, since, corrections))
        except Exception as exc:
            db.log(con, "commons_error", session, where="metricspec", error=repr(exc)[:300])
    for p in packs or []:
        fn = p.fn("session_metrics")
        if fn:
            try:
                out.update(fn(con, events, since, area) or {})
            except Exception as exc:
                db.log(con, "pack_error", session, pack=p.name, where="session_metrics", error=repr(exc)[:300])
    return out


def sessions_in_scope(con, since_ts, after_id=0):
    """(session, task, assignment row, loaded, ts): every session started while a commons task was
    installed, whether or not the assistant loaded the skill (so the share of sessions that load it can
    be reported). ts is when the task was loaded, or the start of the session. after_id: only sessions with a
    log line newer than that id."""
    installed = {r["name"]: r["ts"] for r in con.execute("SELECT name, ts FROM commons_tasks")}
    loads = {}
    for r in con.execute("SELECT * FROM session_log WHERE kind = 'skill' AND ts >= ? ORDER BY id", (since_ts,)):
        name = (json.loads(r["data"]).get("skill") or "").rpartition(":")[2]
        loads.setdefault((r["session"], name), r["ts"])
    out = []
    for r in con.execute("SELECT session, MIN(ts) ts FROM session_log WHERE kind = 'session_start' AND ts >= ?"
                         " AND session IN (SELECT session FROM session_log WHERE id > ?) GROUP BY session ORDER BY ts",
                         (since_ts, after_id)):
        folder = session_folder(con, r["session"])
        off = set(json.loads(folder["off"] or "[]")) if folder else set()   # hidden in that folder: not in it
        for name, since in sorted(installed.items()):
            a = current(con, name, r["ts"])
            if a is None or r["ts"] < since - CLOCK_SLACK or name in off:
                continue
            where = holder(con, name, a)                   # the folder the assistant loads it from
            loaded = (r["session"], where) in loads
            out.append((r["session"], name, a, loaded, loads.get((r["session"], where), r["ts"])))
    return out


def build_reports(con, packs=None, days=REBUILD_DAYS, after_id=0):
    """Build or rebuild the report of each recent session and task (after_id: only sessions logged since). Only
    the fixed fields are written."""
    ensure(con)
    if packs is None:
        from . import packs as packs_mod
        packs = packs_mod.active()
    built = []
    for session, name, a, loaded, first in sessions_in_scope(con, db.now() - days * 86400, after_id):
        sk = con.execute("SELECT * FROM commons_tasks WHERE name = ?", (name,)).fetchone()
        who = task_pseudonym(con, name)
        if not sk or not who:
            continue
        who = {"pseudonym": who}
        spec = json.loads(a["spec"])
        if not is_accepted(con, name, spec):
            continue                                     # nothing is counted before the member accepts
        report_id = hashlib.sha256(f"{who['pseudonym']}\0{session}\0{name}".encode()).hexdigest()[:32]
        corr = con.execute("SELECT counts FROM commons_corrections WHERE session = ? AND task = ?",
                           (session, name)).fetchone()
        last_id = con.execute("SELECT MAX(id) FROM session_log WHERE session = ?", (session,)).fetchone()[0]
        folder = session_folder(con, session)
        counts_for = folder["community"] if folder and folder["server"] == sk["server"] else None
        fits = session_fits(con, session, name, loaded)
        source = hashlib.sha256(json.dumps([last_id, server_id(a), a["skill"], a["spec"], loaded, first,
                                            corr["counts"] if corr else None, sorted(p.name for p in packs),
                                            counts_for, fits],
                                           default=str).encode()).hexdigest()
        same = con.execute("SELECT r.body FROM commons_built b JOIN commons_reports r USING (report_id)"
                           " WHERE b.report_id = ? AND b.source = ?", (report_id, source)).fetchone()
        if same:                                         # nothing it depends on changed since it was built
            built.append(json.loads(same["body"]))
            continue
        events = log(con, session)
        models = [e["model"] for e in events if e["kind"] == "model"]
        tools = [e["tool"] for e in events if e["kind"] == "session_start"]
        start = events[0]["ts"] if events else first
        measured = session_metrics(con, session, first, spec["area"], packs, spec.get("metric_defs"),
                                   json.loads(corr["counts"]) if corr else None)
        allowed = {c["id"] for c in spec["corrections"]} | {"other"}
        body = {
            "format": FORMAT,
            "report_id": report_id,
            "pseudonym": who["pseudonym"], "task": name, "skill": a["skill"],
            "assignment_id": server_id(a),
            "day": datetime.datetime.fromtimestamp(start, datetime.timezone.utc).strftime("%Y-%m-%d"),
            "tool": tools[0] if tools else "unknown", "model": models[-1] if models else "",
            "model_group": model_group(models[-1] if models else None), "loaded": bool(loaded),
            "metrics": {k: measured[k] for k in spec["metrics"] if k in measured},
            "corrections": {k: v for k, v in (json.loads(corr["counts"]) if corr else {}).items() if k in allowed},
            "upstream": provenance.upstream(con, session, model_group, space=sk_community(con, name)),
            "activity": provenance.activity(con, session),
            # the same for this session's reports to other tasks, so that a community gathering several linked
            # tasks counts the session once; it says nothing about the session itself
            "session_key": hashlib.sha256(f"musain-session\0{session}".encode()).hexdigest()[:24],
        }
        assert tuple(body) == REPORT_FIELDS
        if fits is not None:
            body["fits"] = fits                            # did the session need the task (see judge_fit)
        if counts_for and has(con, "folder-community", sk["server"]):
            body["community"] = counts_for                 # the session ran in a folder set to this community
        old = con.execute("SELECT * FROM commons_reports WHERE report_id = ?", (body["report_id"],)).fetchone()
        text = json.dumps(body)
        if old is None:
            con.execute("INSERT INTO commons_reports (report_id, session, task, body, server) VALUES (?,?,?,?,?)",
                        (body["report_id"], session, name, text, sk["server"]))
        elif old["body"] != text:
            con.execute("UPDATE commons_reports SET body = ? WHERE report_id = ?", (text, body["report_id"]))
        con.execute("INSERT OR REPLACE INTO commons_built VALUES (?, ?)", (report_id, source))
        built.append(body)
    con.commit()
    return built


def pending(con, with_server=False):
    """Reports never sent, or changed since they were sent (a late metric). with_server: [(server, body)]."""
    ensure(con)
    rows = [r for r in con.execute("SELECT * FROM commons_reports ORDER BY rowid")
            if hashlib.sha256(r["body"].encode()).hexdigest() != r["sent_hash"]]
    if with_server:
        return [(r["server"], json.loads(r["body"])) for r in rows]
    return [json.loads(r["body"]) for r in rows]


BATCH = 50                                           # reports per request


def _send_one(con, body, server=None):
    """One report on its own: for a server without /api/reports, or one the batch refused. -> answer or None"""
    for b in (body, {k: v for k, v in body.items() if k not in OPTIONAL_FIELDS}):
        try:
            return call(con, "/api/report", b, server=server)
        except ServerError as exc:
            if b is not body or not any(f in str(exc) for f in OPTIONAL_FIELDS):
                return None                              # else: a server from before the fields, try without


def automatic_tasks(con):
    """Installed tasks whose member chose automatic on the site: the site draws their skill, and their reports
    are sent after each session without `send`, since that choice says so."""
    return {r["task"] for r in con.execute("SELECT task, spec FROM commons_assignments a WHERE assignment_id = "
                                           "(SELECT MAX(assignment_id) FROM commons_assignments b WHERE b.task = a.task)")
            if json.loads(r["spec"] or "{}").get("auto")}


def send(con, only=None):
    """Send every pending report (or only those of the tasks in `only`), BATCH to a request, each to the server
    of its task and only there. -> (sent, failed)"""
    sent = failed = 0
    by_server = {}
    for srv, b in pending(con, with_server=True):
        if only is None or b["task"] in only:
            by_server.setdefault(srv, []).append(b)
    chunks = [(srv, bs[i:i + BATCH]) for srv, bs in by_server.items() for i in range(0, len(bs), BATCH)]
    for server, chunk in chunks:
        try:
            answers = call(con, "/api/reports", {"reports": chunk}, server=server)["results"]
        except ServerError as exc:
            if "not found" not in str(exc):
                failed += len(chunk)
                continue
            answers = [None] * len(chunk)                # a server from before batches: one by one
        for body, got in zip(chunk, answers):
            if got is None or "error" in got:
                got = _send_one(con, body, server)
            if got is None:
                failed += 1
                continue
            con.execute("UPDATE commons_reports SET sent_hash = ?, sent_ts = ?, evidence = ? WHERE report_id = ?",
                        (hashlib.sha256(json.dumps(body).encode()).hexdigest(), db.now(),
                         int(bool(got.get("evidence"))), body["report_id"]))
            sent += 1
    con.commit()
    if only is not None:
        return sent, failed
    send_sentences(con)
    if db.setting(con, "share_provenance_summary"):
        try:
            send_summaries(con)
        except ServerError:
            pass                                         # tried again with the next send
    return sent, failed


def summaries(con, now=None, weeks=4):
    """Weekly provenance summaries not sent yet: whole weeks (Monday to Monday, UTC), at most `weeks` back."""
    now = now or db.now()
    today = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).date()
    this_monday = today - datetime.timedelta(days=today.weekday())
    last = meta(con, "summary_week") or ""
    out = []
    for back in range(weeks, 0, -1):
        monday = this_monday - datetime.timedelta(weeks=back)
        y, w, _ = monday.isocalendar()
        week = f"{y}-W{w:02d}"
        if week <= last:
            continue
        start = datetime.datetime.combine(monday, datetime.time(), datetime.timezone.utc).timestamp()
        body = {"format": FORMAT, "week": week} | provenance.summary(con, start, start + 7 * 86400, model_group)
        if body["sessions"]:
            out.append(body)
    return out


def send_summaries(con, now=None):
    """Send the weekly summaries under the public pseudonym. -> how many"""
    n = 0
    for body in summaries(con, now):
        call(con, "/api/provenance-summary", body | {"pseudonym": pseudonym(con)})
        meta(con, "summary_week", body["week"])
        con.commit()
        n += 1
    return n


def backup_in_background():
    """A copy can take a few seconds, so it runs detached from the session that just ended."""
    from . import CORE_ROOT
    try:
        subprocess.Popen([sys.executable, str(CORE_ROOT / "cp.py"), "commons", "backup", "now"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        pass


# ---------- corrections, sorted on this computer ----------

SORT_PROMPT = """Below is a conversation between a user and an AI assistant, then a numbered list of kinds of correction.
Find every place where the user corrects the assistant: says something is wrong, missing, unsupported or must be redone.
A new request, a question out of curiosity or an approval is not a correction.
For each correction, give the kind from the list that fits it. Use "other" when none fits. Count each correction once.
For a correction of kind "other", also write "generic": one sentence that any researcher could have written, of the
form "<what was wrong or missing> when <a generic activity>", for example "the step size was not tuned for each method
when comparing two methods". Leave out every name (of people, projects, methods, datasets, models, files), every
number and every detail of this one piece of work. Write it in lowercase, in English.
Answer with JSON only: [{{"quote": "<the user's words, at most 20 words>", "id": "<kind id or other>", "generic": "<only for other>"}}, ...]. Answer [] when there is none.

Kinds of correction:
{kinds}

Conversation:
{conversation}"""


def sort_prompt(events, since, kinds, max_chars=60000):
    lines = []
    for e in events:
        if e["ts"] < since:
            continue
        if e["kind"] == "prompt" and e.get("text"):
            lines.append(f"USER: {e['text'][:3000]}")
        elif e["kind"] == "turn_end" and e.get("text"):
            lines.append(f"ASSISTANT: {e['text'][:3000]}")
    listed = "\n".join(f"{i}. id {k['id']}: {k['text']}" + "".join(f'\n   example: "{x}"' for x in k.get("examples", [])[:2])
                       for i, k in enumerate(kinds, 1))
    return SORT_PROMPT.format(kinds=listed, conversation="\n\n".join(lines)[-max_chars:])


def _run_model(prompt):
    """Run the sorting prompt with the user's own assistant. MUSAIN_SORT_CMD replaces the command
    (the prompt is appended as the last argument), for example a local model."""
    cmd = os.environ.get("MUSAIN_SORT_CMD")
    env = {**os.environ, "MUSAIN_OFF": "1"}      # this call must not be logged as a session
    if cmd:
        return subprocess.run(cmd.split() + [prompt], capture_output=True, text=True, timeout=300, check=True,
                              cwd=tempfile.gettempdir(), env=env).stdout
    # The conversation is text anyone could have written into it: the sorter gets no tools and no MCP servers,
    # so words in it cannot make it run commands or change files. The prompt goes on standard input.
    argv = ["claude", "-p", "--model", "haiku", "--strict-mcp-config", "--disallowedTools", SORT_DENIED]
    return subprocess.run(argv, input=prompt, capture_output=True, text=True, timeout=300, check=True,
                          cwd=tempfile.gettempdir(), env=env).stdout


SORT_DENIED = "Bash,Edit,Write,MultiEdit,NotebookEdit,WebFetch,WebSearch,Task,Agent,Skill"


def parse_sorted(text, kinds):
    ids = {k["id"] for k in kinds} | {"other"}
    m = re.search(r"\[.*\]", text or "", re.S)
    try:
        items = json.loads(m.group(0)) if m else []
    except ValueError:
        items = []
    out = []
    for it in items if isinstance(items, list) else []:
        if isinstance(it, dict) and isinstance(it.get("quote"), str):
            item = {"quote": it["quote"][:300], "id": it.get("id") if it.get("id") in ids else "other"}
            if item["id"] == "other" and isinstance(it.get("generic"), str) and it["generic"].strip():
                item["generic"] = " ".join(it["generic"].split())[:300]
            out.append(item)
    return out


# ---------- generic sentences, shared only with the member's approval ----------
# A correction that fits no listed kind is rewritten above as one generic sentence. It is checked here, then
# waits for the member's approval (or is approved at once with the setting auto_approve_sentences). The server
# groups similar sentences and shows a group only once 5 different people sent one, so a rare sentence is never
# shown to other members. Sentences that fail the check stay on this computer.

MODEL_RX = re.compile(r"\b(claude|gpt|gemini|grok|llama|qwen|mistral|mixtral|gemma|phi|deepseek|opus|sonnet|haiku|"
                      r"fable|o1|o3|o4)\b", re.I)


def sentence_problem(text, quote=""):
    """Why this generic sentence must not leave the computer, or None. The server checks the same rules."""
    words = text.split()
    if not 4 <= len(words) <= 30 or len(text) > 240:
        return "it should have 4 to 30 words"
    if re.search(r"\d", text):
        return "it holds a number"
    if re.search(r"[/\\@`\"<>{}\[\]#_|]|https?:|www\.|\w\.\w", text):
        return "it holds a path, an address, a file name or code"
    if MODEL_RX.search(text):
        return "it names a model"
    if any(w[:1].isupper() and w.rstrip(".,;:!?") != "I" for w in words[1:]):
        return "it holds a name (a capital letter inside the sentence)"
    rare = {w.lower().strip(".,;:!?'") for w in quote.split() if len(w) >= 6} - COMMON_LONG
    kept = {w.lower().strip(".,;:!?'") for w in words}
    if rare & kept and quote and len(rare & kept) >= 3:
        return "it repeats too many of your own words"
    return None


# Longer words that a generic sentence may share with the quote without carrying anything specific.
COMMON_LONG = set("""analysis compare compared comparing comparison control controlled method methods result results
baseline baselines experiment experiments should without missing tuned tuning before claims claimed figure figures
assumption assumptions conclusion conclusions statistical significance random seeds variance error errors""".split())


def keep_sentences(con, session, task, items):
    """Store the generic sentences of one sorted session: checked, then waiting or approved."""
    auto = db.setting(con, "auto_approve_sentences")
    for it in items:
        if not it.get("generic"):
            continue
        why = sentence_problem(it["generic"], it["quote"])
        status = "held" if why else ("approved" if auto else "waiting")
        con.execute("INSERT OR IGNORE INTO commons_sentences (session, task, quote, text, status, reason, ts)"
                    " VALUES (?,?,?,?,?,?,?)", (session, task, it["quote"], it["generic"], status, why, db.now()))


def sentences(con, status=None):
    ensure(con)
    q, args = "SELECT * FROM commons_sentences", ()
    if status:
        q, args = q + " WHERE status = ?", (status,)
    return [dict(r) for r in con.execute(q + " ORDER BY id", args)]


def decide_sentence(con, which, status):
    """which: an id, or "all" (every waiting sentence). status: approved or declined. -> how many changed"""
    ensure(con)
    if which == "all":
        n = con.execute("UPDATE commons_sentences SET status = ? WHERE status = 'waiting'", (status,)).rowcount
    else:
        n = con.execute("UPDATE commons_sentences SET status = ? WHERE id = ? AND status IN ('waiting', 'approved',"
                        " 'declined')", (status, int(which))).rowcount
    con.commit()
    return n


def edit_sentence(con, sid, text):
    """The member rewrites a sentence. It is checked again; a sentence that passes is approved."""
    ensure(con)
    row = con.execute("SELECT * FROM commons_sentences WHERE id = ? AND sent_ts IS NULL", (int(sid),)).fetchone()
    if row is None:
        return "no unsent sentence with this number"
    text = " ".join(text.split())
    why = sentence_problem(text, row["quote"])
    con.execute("UPDATE commons_sentences SET text = ?, status = ?, reason = ? WHERE id = ?",
                (text, "held" if why else "approved", why, row["id"]))
    con.commit()
    return why


def sentence_batches(con):
    """Approved, unsent sentences -> [(ids, body)], one body per task, under that task's pseudonym."""
    out = []
    for task in [r["task"] for r in con.execute(
            "SELECT DISTINCT task FROM commons_sentences WHERE status = 'approved' AND sent_ts IS NULL")]:
        who = task_pseudonym(con, task)
        if not who:
            continue
        rows = con.execute("SELECT * FROM commons_sentences WHERE task = ? AND status = 'approved' AND sent_ts IS NULL"
                           " ORDER BY id LIMIT 30", (task,)).fetchall()
        items = []
        for r in rows:
            rep = con.execute("SELECT body FROM commons_reports WHERE session = ? AND task = ?",
                              (r["session"], task)).fetchone()
            b = json.loads(rep["body"]) if rep else {}
            items.append({"text": r["text"], "skill": b.get("skill", ""), "model_group": b.get("model_group", "unknown")})
        out.append(([r["id"] for r in rows], {"pseudonym": who, "task": task, "sentences": items}))
    return out


def send_sentences(con):
    """-> how many sentences the server took (a server without this feature: none, they wait)."""
    n = 0
    for ids, body in sentence_batches(con):
        try:
            call(con, "/api/sentences", body, server=task_server(con, body["task"]))
        except ServerError:
            continue
        con.execute(f"UPDATE commons_sentences SET status = 'sent', sent_ts = ? WHERE id IN ({','.join('?' * len(ids))})",
                    [db.now()] + ids)
        n += len(ids)
    con.commit()
    return n


def sort_session(con, session, runner=_run_model):
    """Sort the corrections of one session for each commons task in use in it. The quotes stay here;
    the report carries only one count per kind. -> {task: counts}"""
    ensure(con)
    done = {}
    for sess, name, a, _, first in sessions_in_scope(con, 0):  # _ = loaded
        kinds = json.loads(a["spec"])["corrections"]
        if sess != session or not kinds or not _ or not is_accepted(con, name, json.loads(a["spec"])):
            continue
        items = parse_sorted(runner(sort_prompt(log(con, session), first, kinds)), kinds)
        counts = {k["id"]: 0 for k in kinds} | {"other": 0}
        for it in items:
            counts[it["id"]] += 1
        con.execute("INSERT OR REPLACE INTO commons_corrections VALUES (?,?,?,?,?)",
                    (session, name, json.dumps(counts), json.dumps(items), db.now()))
        keep_sentences(con, session, name, items)
        done[name] = counts
    con.commit()
    return done


# ---------- did the session need the task? ----------
# A report is written for every session and every installed task, so a coding session counts as a session where
# a writing task "did not load". Whether the session needed the task is judged here, by the same model call as the
# sorting of corrections (so only with sort_corrections on), from the session's first requests. Only true or false
# leaves the computer.

FIT_PROMPT = """Below are the first requests a user made to an AI assistant in one session, then a list of tasks, each
with a description of when its skill is meant to be used.
Which tasks would the skill have helped with in this session? A task fits when the requests ask for the job its
description names, even in other words. Sharing a topic or a word is not enough.
Answer with JSON only: the list of names of the tasks that fit, for example ["task-a"]. Answer [] when none fits.

Tasks:
{tasks}

Requests:
{requests}"""


def fit_prompt(requests, tasks):
    listed = "\n".join(f"- {name}: {' '.join((d or '').split())}" for name, d in sorted(tasks.items()))
    asked = "\n\n".join(f"USER: {r[:2000]}" for r in requests)
    return FIT_PROMPT.format(tasks=listed, requests=asked)


def parse_fit(text, names):
    m = re.search(r"\[.*?\]", text or "", re.S)
    try:
        items = json.loads(m.group(0)) if m else None
    except ValueError:
        items = None
    if not isinstance(items, list):
        return None                                      # no answer: leave the session unjudged
    return {x for x in items if isinstance(x, str) and x in names}


def judge_fit(con, session, runner=_run_model, first_requests=3):
    """Judge, for each installed task the session did not load, whether its first requests needed it. One model
    call per session. -> {task: True or False}"""
    ensure(con)
    pending = {}
    for sess, name, a, loaded, _ in sessions_in_scope(con, 0):
        if sess != session or loaded or con.execute(
                "SELECT 1 FROM commons_fits WHERE session = ? AND task = ?", (session, name)).fetchone():
            continue
        row = con.execute("SELECT description FROM commons_tasks WHERE name = ?", (name,)).fetchone()
        pending[name] = row["description"] if row else ""
    requests = [e["text"] for e in log(con, session) if e["kind"] == "prompt" and e.get("text")][:first_requests]
    if not pending or not requests:
        return {}
    fit = parse_fit(runner(fit_prompt(requests, pending)), set(pending))
    if fit is None:
        return {}
    for name in pending:
        con.execute("INSERT OR REPLACE INTO commons_fits VALUES (?,?,?,?)", (session, name, int(name in fit), db.now()))
    con.commit()
    return {name: name in fit for name in pending}


def session_fits(con, session, name, loaded):
    """For a session that did not load the task: True when judged to need it, False when judged not to. None when
    unjudged, and for a loaded session (the server counts a loaded session as needing it)."""
    if loaded:
        return None
    row = con.execute("SELECT fits FROM commons_fits WHERE session = ? AND task = ?", (session, name)).fetchone()
    return None if row is None else bool(row["fits"])


def sort_in_background(session):
    """Sorting takes a model call, so it runs detached from the session that just ended."""
    from . import CORE_ROOT
    try:
        subprocess.Popen([sys.executable, str(CORE_ROOT / "cp.py"), "commons", "sort", "--session", session],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        pass


# ---------- traces, for a company's own server only ----------

def build_trace(con, session, name, a, first, packs=None):
    """The trace of one session and task: the request, the answers the user refused with the objection,
    and the answer the user kept. An answer counts as refused when the user's next message pushes back
    (a pack may define pushed_back(text) -> bool; otherwise no answer is counted as refused)."""
    pushed = None
    for p in packs or []:
        pushed = p.fn("pushed_back") or pushed
    events = [e for e in log(con, session) if e["kind"] in ("prompt", "turn_end")]
    request, answers = None, []          # answers: [answer text, objection or None]
    for i, e in enumerate(events):
        if e["kind"] == "prompt" and request is None and (i + 1 < len(events)) and events[i + 1]["ts"] >= first - 60:
            request = e["text"]
        elif e["kind"] == "turn_end" and request is not None and e.get("text"):
            answers.append([e["text"], None])
        elif e["kind"] == "prompt" and answers and pushed and pushed(e.get("text") or ""):
            answers[-1][1] = e["text"]
    if request is None or not answers:
        return None
    who = task_pseudonym(con, name)
    kept = answers[-1][0] if answers[-1][1] is None else None
    return {"trace_id": hashlib.sha256(f"{who}\0{session}\0{name}\0trace".encode()).hexdigest()[:32],
            "pseudonym": who, "task": name, "skill": a["skill"], "ts": first, "request": request,
            "kept": kept, "refused": [{"answer": t, "objection": o} for t, o in answers if o is not None]}


def send_traces(con, packs=None, days=REBUILD_DAYS):
    """Send the traces of recent sessions. Only when the user turned send_traces on, and the server takes
    them only if it is a company's own (the shared server refuses). -> (sent, refused by the server)"""
    if not db.setting(con, "send_traces"):
        return 0, 0
    if packs is None:
        from . import packs as packs_mod
        packs = packs_mod.active()
    sent = failed = 0
    for session, name, a, loaded, first in sessions_in_scope(con, db.now() - days * 86400):
        trace = build_trace(con, session, name, a, first, packs) if loaded else None
        if trace is None:
            continue
        try:
            call(con, "/api/trace", trace, server=task_server(con, name))
            sent += 1
        except ServerError:
            failed += 1
    return sent, failed


# ---------- command line ----------

USAGE = """musain commons <command>

login <url>            connect this computer to a commons server (confirm in your browser). Connecting to a
                       second server (your organisation's own) keeps the first: tasks from both can be installed
join <url> <token>     connect with a token made on the website (My page)
servers                the servers this computer is connected to
logout <url>           disconnect from a server; its tasks are removed from this computer
install <task> [--server URL]
                       install a task from the commons (its skills are served by the server, one per week);
                       shows what its area counts and asks you to accept (--yes accepts without asking).
                       A task that looks like one you have asks first (--anyway installs it without asking)
accept <task>          show what the task's area counts now, and accept it
install --collection <name>     install every task of a collection; tasks added to it later arrive too
publish <folder> [--area A] [--language L] [--kind K] [--community C] [--note N] [--anonymous] [--server URL]
                       share a folder (its SKILL.md and the files beside it): a new task when --area is given,
                       else a new skill for the task with the folder's name. Kinds: skill, standard, examples,
                       check. A new task needs its language (en, fr, ...): --language, or language: in SKILL.md
uninstall <task>       (or --collection <name>)
runner --token T [--once] [--frameworks DIR] [--server URL]
                       run the offline screenings a community's admins start (the token comes from the task's
                       Screen offline page); frameworks: DIR/<name>/framework.json, dummy built in
review <task> [skill] [--no-container] [--keep]
                       admins: try the skills of a task that wait for review in a sandbox on this computer
                       (Docker, no network); shows what their programs try when they start
search <words>         find tasks by name, tags, description or text
collections            the collections you can see
list                   tasks you can see on each server
status                 installed tasks, the skill you have now and until when
use <task>             print the skill you have now
folder [<community>|--none]
                       set this folder (its git root) to one community you subscribed to: sessions here get
                       only its tasks (and those you took one by one) and count for it. Without a name: show
                       the setting. --none: every task again. Takes effect in the next session
preview                print exactly what would be sent
send                   send the pending reports
traces                 send full traces to your organisation's own server (off unless you turned it on)
sort [--session ID]    sort the corrections of a session into the area's list (uses your assistant)
corrections            what was counted, with your own words (never sent)
sentences              generic sentences written from corrections that fit no listed kind, and their state
approve <n>|all        share a waiting sentence (or all of them); `musain settings auto_approve_sentences on`
                       approves new ones without asking
decline <n>|all        never share it
edit <n> <sentence>    rewrite a sentence in your words; it is checked again, then approved
delete                 remove everything you sent from every server
forget                 erase the provenance log on this computer (which sessions used what others produced)
backup on|off|now      keep an encrypted copy of that log on the server (you keep the key)
restore CODE           bring the log back on a new or second computer, from your recovery code
"""


def each_server(con, path):
    """The answer of every connected server to one GET -> [(prefix naming the server when there are several, answer)].
    A server that cannot be reached is left out when another one answers."""
    places = connected(con) or [(None, primary(con))]
    out, failed = [], None
    for server, url in places:
        try:
            out.append((f"[{host(url)}] " if len(places) > 1 else "", call(con, path, server=server)))
        except ServerError as e:
            failed = e
    if not out and failed:
        raise failed
    return out


def pick_server(con, url):
    try:
        return server_named(con, safe_url(url))
    except KeyError:
        raise ServerError(f"this computer is not connected to {url}: musain commons login {url}")


def ask_to_count(name, lines, out, yes=False, ask=None):
    """Show what the area counts in the member's sessions; True if they accept."""
    print(f"While {name} is installed, the plugin counts in your sessions, on this computer:", file=out)
    for line in lines or ["- nothing"]:
        print(line, file=out)
    print("Only these numbers are sent, and only when you send reports.", file=out)
    if yes:
        return True
    if ask is None and not sys.stdin.isatty():
        print(f"Not accepted yet: nothing is counted until you run `musain commons accept {name}`.", file=out)
        return False
    answer = (ask or input)("Accept? [y/N] ").strip().lower()
    if answer not in ("y", "yes"):
        print(f"Not accepted: nothing is counted. Accept later with `musain commons accept {name}`.", file=out)
        return False
    return True


def cli(con, argv, out=None):
    out = out or sys.stdout
    ensure(con)
    cmd, rest = (argv[0], argv[1:]) if argv else ("help", [])
    try:
        if cmd == "login" and len(rest) == 1:
            name = login(con, rest[0], out)
            print(f"Connected as {name}. Next: musain commons list, then musain commons install <task>.",
                  file=out)
            if len(connected(con)) > 1:
                print("This computer is connected to " + " and ".join(host(u) for _, u in connected(con))
                      + ". Each task you install keeps its own server.", file=out)
        elif cmd == "join" and len(rest) == 2:
            print(f"Connected. Your pseudonym on the public commons is {join(con, rest[0], rest[1])}.", file=out)
        elif cmd == "servers":
            for server, url in connected(con):
                n = con.execute("SELECT COUNT(*) FROM commons_tasks WHERE server IS ?", (server,)).fetchone()[0]
                print(f"{url}  ({n} task{'s' if n != 1 else ''} installed)", file=out)
            if not connected(con):
                print("Not connected: musain commons login <server address>", file=out)
        elif cmd == "logout" and len(rest) == 1:
            gone = logout(con, rest[0])
            print(f"Disconnected from {rest[0]}" + (f" and removed {', '.join(gone)}." if gone else "."), file=out)
        elif cmd == "accept" and len(rest) == 1:
            lines = counted(con, rest[0])
            if lines is None:
                print(f"The task {rest[0]} is not installed here.", file=out)
                return 1
            if ask_to_count(rest[0], lines, out, yes=False):
                accept(con, rest[0])
                print("Accepted. Reports for this task are built from your next session.", file=out)
        elif cmd == "install" and rest and rest[0] == "--collection" and len(rest) in (2, 3):
            new = install_collection(con, rest[1], accept_counting=False)
            for task in new:
                if ask_to_count(task, counted(con, task), out, yes="--yes" in rest):
                    accept(con, task)
            print(f"Installed the collection {rest[1]}: " + (", ".join(new) if new else "nothing new") + ". Tasks "
                  "added to it later are installed at the start of a session, once a day.", file=out)
        elif cmd == "uninstall" and len(rest) == 2 and rest[0] == "--collection":
            gone = uninstall_collection(con, rest[1])
            print(f"Removed the collection {rest[1]}" + (f" and {', '.join(gone)}." if gone else "."), file=out)
        elif cmd == "search" and rest:
            q = urllib.parse.quote(" ".join(rest))
            for where, got in each_server(con, f"/api/search?q={q}"):
                for s in got["tasks"][:20]:
                    tags = " ".join("#" + t for t in s.get("tags") or [])
                    print(f"{where}{s['name']}  {tags}  {s['description']}", file=out)
        elif cmd == "collections":
            for where, got in each_server(con, "/api/collections"):
                for c in got["collections"]:
                    print(f"{where}{c['name']}  {c['title']}  ({len(c['tasks'])} tasks: {', '.join(c['tasks'])})",
                          file=out)
        elif cmd == "runner" and "--token" in rest:
            from . import runner
            pairs = [r for r in rest if r not in ("--once", "--keep")]
            opts = dict(zip(pairs[::2], pairs[1::2]))
            url = opts.get("--server") or os.environ.get("MUSAIN_COMMONS_URL") or meta(con, "url")
            if not url:
                print("Give the server: --server https://...", file=out)
                return 2
            if "--once" in rest:
                if not runner.once(url, opts["--token"], opts.get("--frameworks"), out, keep="--keep" in rest):
                    print("No screening waits.", file=out)
                return 0
            runner.loop(url, opts["--token"], opts.get("--frameworks"), out=out, keep="--keep" in rest)
        elif cmd == "review" and rest:
            from . import sandbox
            container = False if "--no-container" in rest else None
            keep = "--keep" in rest
            rest = [r for r in rest if r not in ("--no-container", "--keep")]
            path = f"/api/review/{rest[0]}" + (f"?skill={rest[1]}" if len(rest) > 1 else "")
            got = None
            for server, _ in connected(con):               # the server where it waits for review
                if not has(con, "review-files", server):
                    continue
                try:
                    got = call(con, path, server=server)
                    break
                except ServerError as e:
                    if e.code != 404:
                        raise
            if got is None:
                need_feature(con, "review-files", "Trying a skill's programs")
                got = call(con, path)
            if not got["skills"]:
                print(f"No skill of {rest[0]} waits for review.", file=out)
                return 0
            for skill in got["skills"]:
                if skill.get("findings"):
                    print("The site's checks found: " + "; ".join(f"{f['what']} ({f['where']})"
                                                                for f in skill["findings"][:6]), file=out)
                report = sandbox.review(skill, container=container, keep=keep)
                for line in sandbox.describe(report):
                    print(line, file=out)
                if keep:
                    print(f"Files kept in {report['folder']}", file=out)
            print("Approve or decline on the site, in Review.", file=out)
        elif cmd == "publish" and rest:
            anonymous = "--anonymous" in rest
            rest = [r for r in rest if r != "--anonymous"]
            opts = dict(zip(rest[1::2], rest[2::2]))
            unknown = set(opts) - {"--area", "--kind", "--community", "--note", "--language", "--server"}
            if unknown or len(rest) % 2 == 0:
                print(USAGE, file=out)
                return 2
            got = publish(con, rest[0], opts.get("--area"), opts.get("--kind"), opts.get("--community"),
                          opts.get("--note", ""), opts.get("--language"), anonymous,
                          server=pick_server(con, opts["--server"]) if "--server" in opts else None)
            said = {"active": "It is served now.", "pending": "It waits for an admin's review.",
                    "rejected": "It was refused."}.get(got["status"], got["status"])
            print(f"Published {got['task']}, skill {got['skill'][:6]}. {said}", file=out)
            for finding in got.get("findings") or []:
                print(f"  {finding['level']}: {finding['what']} ({finding['where']})", file=out)
            return 1 if got["status"] == "rejected" else 0
        elif cmd == "install" and rest:
            yes, anyway = "--yes" in rest, "--anyway" in rest
            rest = [r for r in rest if r not in ("--yes", "--anyway")]
            opts = dict(zip(rest[1::2], rest[2::2]))
            server = pick_server(con, opts["--server"]) if "--server" in opts else "any"
            try:
                folder = install(con, rest[0], opts.get("--dir"), accept_counting=False, server=server,
                                 lookalikes="ignore" if anyway else "ask")
            except Lookalike as like:
                print(f"{like}.", file=out)
                if not sys.stdin.isatty() or input("Install it anyway? [y/N] ").strip().lower() not in ("y", "yes"):
                    print("Not installed. To install it anyway: "
                          f"musain commons install {rest[0]} --anyway", file=out)
                    return 1
                folder = install(con, rest[0], opts.get("--dir"), accept_counting=False, server=server,
                                 lookalikes="ignore")
            if folder is None:
                print(f"Not installed: a copy of {rest[0]} you already have serves it, from its own community.",
                      file=out)
                return 0
            if ask_to_count(rest[0], counted(con, rest[0]), out, yes):
                accept(con, rest[0])
            where = folder if isinstance(folder, Path) else " and ".join(str(f) for f in folder)
            print(f"Installed {rest[0]} in {where}. Its text can change once a week; you will see a line "
                  "when it does. Reports are sent only after `musain settings auto_send_reports on`, "
                  "or by `musain commons send`.", file=out)
        elif cmd == "uninstall" and rest:
            uninstall(con, rest[0])
            print(f"Removed {rest[0]}.", file=out)
        elif cmd == "list":
            for where, got in each_server(con, "/api/tasks"):
                for s in got["tasks"]:
                    print(f"{where}{s['name']}  [{s['area']}, {s['label']}, {s['skills']} skills]  {s['description']}",
                          file=out)
        elif cmd == "status":
            several = len(connected(con)) > 1
            for s in con.execute("SELECT name, server FROM commons_tasks ORDER BY name").fetchall():
                a = refresh(con, s["name"])
                until = datetime.datetime.fromtimestamp(a["end"]).strftime("%Y-%m-%d") if a else "?"
                print(f"{s['name']}: skill {a['skill'][:6] if a else '?'} until {until}"
                      + (f", from {host(url_of(con, s['server']))}" if several else "")
                      + (f" ({a['note']})" if a and a["note"] else ""), file=out)
            for line in notices(con):
                print(line, file=out)
        elif cmd == "use" and rest:
            return use(con, rest[0], out)
        elif cmd == "folder" and len(rest) <= 1:
            return folder_cli(con, rest[0] if rest else None, out)
        elif cmd == "preview":
            build_reports(con)
            todo = pending(con)
            print(json.dumps(todo, indent=2), file=out)
            weekly = summaries(con) if db.setting(con, "share_provenance_summary") else []
            if weekly:
                print(json.dumps(weekly, indent=2), file=out)
            batches = sentence_batches(con)
            if batches:
                print(json.dumps([b for _, b in batches], indent=2), file=out)
            n_sent = sum(len(ids) for ids, _ in batches)
            print(f"{len(todo)} reports" + (f" and {len(weekly)} weekly summaries" if weekly else "")
                  + (f" and {n_sent} approved sentences" if n_sent else "")
                  + " would be sent. Nothing else leaves this computer"
                  + (", apart from the encrypted backup, which the server cannot read." if backup.key(con) else "."),
                  file=out)
        elif cmd == "send":
            build_reports(con)
            sent, failed = send(con)
            print(f"Sent {sent} reports." + (f" {failed} could not be sent and will be retried." if failed else ""),
                  file=out)
        elif cmd == "traces":
            if not db.setting(con, "send_traces"):
                print("Traces are off. They hold your requests and the assistant's answers in full. Turn them on "
                      "with `musain settings send_traces on`, only for a server your organisation runs.", file=out)
            else:
                sent, failed = send_traces(con)
                print(f"Sent {sent} traces." + (f" The server refused {failed}." if failed else ""), file=out)
        elif cmd == "sort":
            session = rest[1] if len(rest) == 2 and rest[0] == "--session" else None
            if session is None:
                row = con.execute("SELECT session FROM session_log WHERE kind = 'skill' ORDER BY id DESC LIMIT 1").fetchone()
                session = row["session"] if row else None
            for name, counts in (sort_session(con, session) if session else {}).items():
                print(f"{name}: " + ", ".join(f"{k} {v}" for k, v in counts.items() if v), file=out)
            for name, needed in (judge_fit(con, session) if session else {}).items():
                print(f"{name}: {'needed' if needed else 'not needed'} in this session", file=out)
            build_reports(con)
            if db.setting(con, "auto_send_reports"):
                send(con)
        elif cmd == "corrections":
            for r in con.execute("SELECT * FROM commons_corrections ORDER BY ts").fetchall():
                for it in json.loads(r["items"]):
                    print(f"{r['task']}  {it['id']}: {it['quote']}", file=out)
        elif cmd == "sentences":
            said = {"waiting": "waiting for you", "approved": "approved, sent with the next reports",
                    "declined": "declined, never sent", "held": "kept here", "sent": "sent"}
            rows = sentences(con)
            for r in rows:
                print(f"{r['id']:>4}  [{said.get(r['status'], r['status'])}{': ' + r['reason'] if r['reason'] else ''}]"
                      f"  {r['task']}\n      shared as: {r['text']}\n      your words (never sent): {r['quote']}",
                      file=out)
            if not rows:
                print("No sentences yet. They are written when your corrections are sorted "
                      "(`musain settings sort_corrections on`) and fit no kind on the area's list.", file=out)
            print("The server shows a sentence to others only within a group of similar sentences from at least 5 "
                  "people.", file=out)
        elif cmd in ("approve", "decline") and len(rest) == 1:
            n = decide_sentence(con, rest[0], "approved" if cmd == "approve" else "declined")
            print(f"{'Approved' if cmd == 'approve' else 'Declined'} {n} sentence{'s' if n != 1 else ''}.", file=out)
        elif cmd == "edit" and len(rest) >= 2:
            why = edit_sentence(con, rest[0], " ".join(rest[1:]))
            print(f"Not approved: {why}." if why else "Saved and approved.", file=out)
            return 1 if why else 0
        elif cmd == "backup" and rest == ["on"]:
            code = backup.turn_on(con)
            if code is None:
                print("Backups are already on for this computer.", file=out)
            else:
                print("Backups are on. This is your recovery code. It is shown once and never sent; keep it "
                      "somewhere safe (a password manager). Without it nobody, including you, can read the copy.\n\n"
                      f"    {code}\n\nOn another computer: musain commons restore <code>.", file=out)
                n = backup.upload(con, call, db.now())
                print(f"Sent the first encrypted copy ({n} part{'s' if n != 1 else ''}).", file=out)
        elif cmd == "backup" and rest == ["now"]:
            n = backup.upload(con, call, db.now())
            print(f"Sent an encrypted copy of the provenance log ({n} part{'s' if n != 1 else ''}).", file=out)
        elif cmd == "backup" and rest == ["off"]:
            got = call(con, "/api/backup/delete", {})
            con.execute("DELETE FROM meta WHERE key LIKE 'backup:%'")
            con.commit()
            print(f"Backups are off. Removed {got.get('deleted', 0)} copies from the server and the key from this "
                  "computer.", file=out)
        elif cmd == "backup" and rest in ([], ["status"]):
            last = backup._meta(con, "last")
            print("Backups are " + ("on" if backup.key(con) else "off") + "." + (
                f" Last copy: {datetime.datetime.fromtimestamp(float(last)).strftime('%Y-%m-%d %H:%M')}."
                if last else ""), file=out)
        elif cmd == "restore" and len(rest) == 1:
            backup.use_code(con, rest[0])
            n = backup.restore(con, call)
            print(f"Restored: {n} sessions added to this computer's log. Backups are on here too.", file=out)
        elif cmd == "forget":
            n = provenance.forget(con)
            print(f"Erased the provenance log on this computer ({n} sessions).", file=out)
        elif cmd == "delete":
            n = sum(call(con, "/api/delete", {}, server=server).get("deleted", 0) for server, _ in connected(con))
            con.execute("UPDATE commons_reports SET sent_hash = NULL, sent_ts = NULL")
            con.commit()
            print(f"Deleted {n} reports from the server" + ("s." if len(connected(con)) > 1 else "."), file=out)
        else:
            print(USAGE, file=out)
            return 0 if cmd == "help" else 2
    except ServerError as e:
        print(f"Not done: {e}", file=out)
        return 1
    return 0


# ---------- a folder for one community (`musain commons folder <community>`) ----------
#
# Sessions in a folder set to a community get only the tasks it serves (its own and those of the communities above
# it), plus the tasks the member took one by one, and their reports count for that community. The other installed
# tasks are hidden there through Claude Code's skillOverrides ("off") in the folder's .claude/settings.local.json,
# which Claude Code reads at the start of a session. Everything stays installed in ~/.claude/skills.

SETTINGS_LOCAL = Path(".claude") / "settings.local.json"


def folder_root(cwd=None):
    return provenance.project_root(cwd or os.getcwd())


def folder_of(con, cwd):
    """The folder setting that covers cwd (the deepest one), or None."""
    if not cwd:
        return None
    cwd, best = os.path.abspath(cwd), None
    for r in con.execute("SELECT * FROM commons_folders").fetchall():
        p = r["path"]
        if (cwd == p or cwd.startswith(p.rstrip(os.sep) + os.sep)) and (best is None or len(p) > len(best["path"])):
            best = r
    return best


def session_folder(con, session):
    r = con.execute("SELECT data FROM session_log WHERE session = ? AND kind = 'session_start' ORDER BY id LIMIT 1",
                    (session,)).fetchone()
    return folder_of(con, json.loads(r["data"]).get("cwd")) if r else None


def set_folder(con, community, cwd=None, server=None):
    """Set the folder to a community. -> (the server's answer, the tasks hidden there)"""
    ensure(con)
    need_feature(con, "folder-community", "setting a folder to a community", server)
    got = call(con, f"/api/community/{urllib.parse.quote(community)}/tasks", server=server)
    root = folder_root(cwd)
    old = con.execute("SELECT off FROM commons_folders WHERE path = ?", (root,)).fetchone()
    con.execute("INSERT OR REPLACE INTO commons_folders (path, community, server, title, keep, off, synced)"
                " VALUES (?,?,?,?,?,?,?)", (root, got["community"], server, got.get("title") or community,
                                            json.dumps(sorted(set(got["tasks"]) | set(got.get("singles") or []))),
                                            old["off"] if old else "[]", db.now()))
    con.commit()
    return got, apply_folder(con, root)


def clear_folder(con, cwd=None):
    """Every task again in this folder. -> whether it was set"""
    ensure(con)
    root = folder_root(cwd)
    row = con.execute("SELECT * FROM commons_folders WHERE path = ?", (root,)).fetchone()
    if not row:
        return False
    write_overrides(root, set(json.loads(row["off"] or "[]")), [])
    con.execute("DELETE FROM commons_folders WHERE path = ?", (root,))
    con.commit()
    return True


def apply_folder(con, root):
    """Hide, in this folder, the installed tasks of the folder's server that its community does not keep on."""
    row = con.execute("SELECT * FROM commons_folders WHERE path = ?", (root,)).fetchone()
    keep = set(json.loads(row["keep"] or "[]"))
    installed = {r[0] for r in con.execute("SELECT name FROM commons_tasks WHERE server IS ?", (row["server"],))}
    off = sorted(installed - keep)
    write_overrides(root, set(json.loads(row["off"] or "[]")), off)
    con.execute("UPDATE commons_folders SET off = ? WHERE path = ?", (json.dumps(off), root))
    con.commit()
    return off


def write_overrides(root, before, off):
    """Rewrite this plugin's entries in the folder's skillOverrides: drop the ones it wrote before (still "off"),
    add the new ones, keep everything else the person or Claude Code wrote."""
    path = Path(root) / SETTINGS_LOCAL
    data = {}
    if path.exists():
        try:
            data = json.loads(path.read_text() or "{}")
        except ValueError:
            raise ServerError(f"{path} is not valid JSON: fix it, then run this again")
    over = dict(data.get("skillOverrides") or {})
    for name in before:
        if over.get(name) == "off":
            del over[name]
    over.update((name, "off") for name in off)
    if over:
        data["skillOverrides"] = over
    else:
        data.pop("skillOverrides", None)
    if not data and not path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".musain-tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    os.replace(tmp, path)
    exclude = Path(root) / ".git" / "info" / "exclude"     # a personal setting: never committed by accident
    if exclude.parent.parent.is_dir():
        have = exclude.read_text() if exclude.exists() else ""
        if str(SETTINGS_LOCAL) not in have.split("\n"):
            exclude.parent.mkdir(exist_ok=True)
            exclude.write_text(have + ("" if not have or have.endswith("\n") else "\n") + f"{SETTINGS_LOCAL}\n")


def sync_folders(con, every=60):
    """At a session start: ask again what each folder's community serves (tasks added to it, subscriptions
    changed) and hide, in each folder, what was installed since. A folder that is gone is forgotten."""
    ensure(con)
    for row in con.execute("SELECT * FROM commons_folders").fetchall():
        if not os.path.isdir(row["path"]):
            con.execute("DELETE FROM commons_folders WHERE path = ?", (row["path"],))
            continue
        if db.now() - (row["synced"] or 0) >= every:
            try:
                got = call(con, f"/api/community/{urllib.parse.quote(row['community'])}/tasks", server=row["server"])
                con.execute("UPDATE commons_folders SET keep = ?, title = ?, synced = ? WHERE path = ?",
                            (json.dumps(sorted(set(got["tasks"]) | set(got.get("singles") or []))),
                             got.get("title") or row["title"], db.now(), row["path"]))
            except ServerError:
                pass                                   # keep what we knew
        try:
            apply_folder(con, row["path"])
        except (OSError, ServerError):
            continue
    con.commit()


def folder_cli(con, arg, out):
    root = folder_root()
    if arg == "--none":
        print(f"{root}: every task again, from the next session." if clear_folder(con) else
              f"{root} was not set to a community.", file=out)
        return 0
    if arg:
        got, off = set_folder(con, arg)
        print(f"{root} is set to {got['title']}. From the next session here, your assistant gets its tasks "
              f"and those you took one by one; {len(off)} other task{'s' if len(off) != 1 else ''} "
              f"{'are' if len(off) != 1 else 'is'} hidden here ({SETTINGS_LOCAL}). Sessions here count for "
              f"{got['title']}.", file=out)
        if not got.get("subscribed"):
            print(f"You are not subscribed to {got['title']}: subscribe on the site to get its tasks.", file=out)
        return 0
    row = folder_of(con, os.getcwd())
    if not row:
        print(f"{root} is not set to a community: every task you have is on here, and a session counts for the "
              f"narrowest community you subscribed to that has the task.", file=out)
        return 0
    off = json.loads(row["off"] or "[]")
    print(f"{row['path']} is set to {row['title']}. Hidden here: {', '.join(off) or 'nothing'}.", file=out)
    return 0
