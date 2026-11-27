"""The plugin's side of the learning commons.

What happens on this computer:
  - `commonplace commons join/install` connect to the shared server and install a skill. The installed
    SKILL.md holds the version the SERVER drew for this user and period (the plugin never draws). At the
    start of a session after the period ended, the plugin asks the server for the next draw and rewrites
    the file. (A first design had SKILL.md run a command that printed the instructions; in a real session
    the assistant refused to follow instructions fetched that way, so the text is now in the file itself.)
  - Every session is logged in full, here only (table session_log), once a commons skill is installed.
  - For each session where a commons skill was in use, one report is built from a fixed list of fields
    (see REPORT_FIELDS). `commonplace commons preview` prints exactly what would be sent.
  - Optionally, corrections the user made are sorted into the category's list by a prompt run on this
    computer; only the counts go into the report.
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

from . import kinds, store as db

FORMAT = 1
REPORT_FIELDS = ("format", "report_id", "pseudonym", "skill", "version", "assignment_id", "day", "tool", "model",
                 "model_group", "loaded", "metrics", "corrections")
PUBLIC = "public"
TIMEOUT = 4
REBUILD_DAYS = 14          # reports of sessions this recent are rebuilt, so a late metric gets sent
SHELL_KEEP = 4000
CLOCK_SLACK = 300         # the server's clock and this one may differ a little

SCHEMA = """
CREATE TABLE IF NOT EXISTS session_log (id INTEGER PRIMARY KEY, ts REAL, session TEXT, kind TEXT, data TEXT);
CREATE INDEX IF NOT EXISTS session_log_session ON session_log (session, id);
CREATE TABLE IF NOT EXISTS commons_pseudonyms (community TEXT PRIMARY KEY, pseudonym TEXT);
CREATE TABLE IF NOT EXISTS commons_skills (name TEXT PRIMARY KEY, community TEXT, category TEXT, folder TEXT, ts REAL,
    description TEXT);
CREATE TABLE IF NOT EXISTS commons_assignments (assignment_id INTEGER PRIMARY KEY, skill TEXT, version TEXT,
    chance REAL, start REAL, end REAL, text TEXT, note TEXT, spec TEXT, previous TEXT, noticed INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS commons_reports (report_id TEXT PRIMARY KEY, session TEXT, skill TEXT, body TEXT,
    sent_hash TEXT, sent_ts REAL, evidence INTEGER);
CREATE TABLE IF NOT EXISTS commons_collections (name TEXT PRIMARY KEY, skills TEXT, synced REAL);
CREATE TABLE IF NOT EXISTS commons_notices (id INTEGER PRIMARY KEY, text TEXT);
CREATE TABLE IF NOT EXISTS commons_corrections (session TEXT, skill TEXT, counts TEXT, items TEXT, ts REAL,
    PRIMARY KEY (session, skill));
CREATE TABLE IF NOT EXISTS commons_accepted (skill TEXT, spec_hash TEXT, ts REAL, PRIMARY KEY (skill, spec_hash));
"""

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
    db.ensure(con, SCHEMA)


def meta(con, key, value=None):
    if value is not None:
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (f"commons:{key}", value))
        return value
    row = con.execute("SELECT value FROM meta WHERE key = ?", (f"commons:{key}",)).fetchone()
    return row["value"] if row else None


def enabled(con):
    ensure(con)
    return con.execute("SELECT 1 FROM commons_skills LIMIT 1").fetchone() is not None


# ---------- talking to the server ----------

class ServerError(Exception):
    pass


def call(con, path, body=None, timeout=TIMEOUT):
    url, token = os.environ.get("COMMONPLACE_COMMONS_URL") or meta(con, "url"), meta(con, "token")
    if not url:
        raise ServerError("not connected: run `commonplace commons login <server address>`")
    req = urllib.request.Request(url.rstrip("/") + path, data=None if body is None else json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            reason = json.loads(e.read().decode()).get("error")
        except Exception:
            reason = None
        raise ServerError(reason or f"the server answered {e.code}")
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise ServerError(f"the server could not be reached ({e})")


def pseudonym(con, community=PUBLIC):
    """A random name for this user in one community, made here, different in every community."""
    ensure(con)
    row = con.execute("SELECT pseudonym FROM commons_pseudonyms WHERE community = ?", (community,)).fetchone()
    if row:
        return row["pseudonym"]
    got = call(con, "/api/pseudonym", {"community": community, "pseudonym": secrets.token_hex(8)})["pseudonym"]
    con.execute("INSERT INTO commons_pseudonyms VALUES (?, ?)", (community, got))
    con.commit()
    return got


def _post(url, path, body, timeout=10):
    req = urllib.request.Request(url.rstrip("/") + path, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        raise ServerError(f"the server answered {e.code}")
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise ServerError(f"the server could not be reached ({e})")


def login(con, url, out=None, open_browser=True, sleep=None, label=None):
    """Sign this computer in through the browser: the server shows a code, the person confirms it on the
    website, and the plugin collects a token (kept here, in the store, readable by this user only)."""
    import platform
    import time
    import webbrowser
    out = out or sys.stdout
    sleep = sleep or time.sleep
    url = url.rstrip("/")
    if not url.startswith(("https://", "http://127.0.0.1", "http://localhost")):
        raise ServerError("the address must start with https://")
    start = _post(url, "/api/device/start", {"label": label or f"{platform.node() or 'computer'}"[:60]})
    verify = start["verify_url"] if start["verify_url"].startswith("http") else url + start["verify_url"]
    print(f"Open {verify}\nand check that it shows the code {start['user_code']}. Waiting for you to confirm...",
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
        got = _post(url, "/api/device/poll", {"device_code": start["device_code"]})
        if got["status"] == "approved":
            join(con, url, got["token"])
            return got["account"]
        if got["status"] in ("declined", "expired"):
            raise ServerError("the sign-in was cancelled or expired; run the login command again")
    raise ServerError("no confirmation within 10 minutes; run the login command again")


def join(con, url, token):
    ensure(con)
    meta(con, "url", url)
    meta(con, "token", token)
    con.commit()
    return pseudonym(con)


# ---------- installed skills and their current version ----------

FRONT_RX = re.compile(r"\A---\n.*?\n---\n", re.S)
SKILL_NAME_RX = re.compile(r"[a-z0-9][a-z0-9-]{1,59}")


# Where each tool reads personal skills. Codex, Cursor, Copilot and Gemini CLI all read ~/.agents/skills;
# Claude Code reads ~/.claude/skills. (Cursor also reads ~/.claude/skills: it may list the skill twice.)
TOOL_HOMES = {"claude_code": ".claude", "codex_cli": ".codex", "cursor": ".cursor", "copilot_cli": ".copilot",
              "gemini_cli": ".gemini"}


def skill_dirs(home=None):
    """The skills folders to write an installed skill into, for the tools present on this computer.
    COMMONPLACE_SKILL_DIRS (folders separated by the path separator) replaces the choice."""
    given = os.environ.get("COMMONPLACE_SKILL_DIRS")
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


MANIFEST = ".commonplace-files"     # in each installed folder: the files the plugin wrote there, to remove later


def write_skill(con, name):
    """Write the current version of an installed item into its folder (one per tool's skills folder): the main
    text as SKILL.md, under a header the plugin owns, and the version's other files beside it. Files of an
    earlier version that this one no longer has are removed. -> the first folder.

    The header holds only the name and the description, both written by the plugin. The version's list of
    tools is NOT written as allowed-tools: that line lets the assistant use those tools without asking the
    person, and the list comes from whoever wrote the version. The assistant asks as usual."""
    sk = con.execute("SELECT * FROM commons_skills WHERE name = ?", (name,)).fetchone()
    a = current(con, name)
    if not sk or not a or not SKILL_NAME_RX.fullmatch(name):
        return None
    spec = json.loads(a["spec"] or "{}")
    key = spec.get("kind") or kinds.DEFAULT
    files = spec.get("files") or {}
    if key not in kinds.KINDS or kinds.check_files(key, files):
        return None                       # never trust the server with paths: the same rules as at upload
    description = " ".join(str(sk["description"] or "").split())[:1000]
    head = f"---\nname: {name}\ndescription: {json.dumps(description)}\n"   # a quoted string, whatever it holds
    main = head + "---\n\n" + FRONT_RX.sub("", a["text"]).strip() + "\n"
    folders = folders_of(sk)
    for folder in folders:
        INSTALLERS.get(key, write_folder)(folder, main, files)
    return folders[0] if folders else None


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


def last_model(con):
    row = con.execute("SELECT data FROM session_log WHERE kind = 'model' ORDER BY id DESC LIMIT 1").fetchone()
    return json.loads(row["data"]).get("model") if row else None


def current(con, name, at=None):
    t = (db.now() if at is None else at) + CLOCK_SLACK
    return con.execute("SELECT * FROM commons_assignments WHERE skill = ? AND start <= ? ORDER BY assignment_id DESC"
                       " LIMIT 1", (name, t)).fetchone()


def refresh(con, name, at=None):
    """Ask the server for this period's version when the stored one has ended. Without a network the
    stored version stays. -> the assignment row, or None when there never was one."""
    ensure(con)
    t = db.now() if at is None else at
    cur = current(con, name, t)
    if cur and cur["end"] > t:
        return cur
    sk = con.execute("SELECT * FROM commons_skills WHERE name = ?", (name,)).fetchone()
    if sk is None:
        return cur
    try:
        a = call(con, "/api/assign", {"pseudonym": pseudonym(con, sk["community"]), "skill": name,
                                      "model_group": model_group(last_model(con))})
    except ServerError:
        return cur
    spec = {"metrics": a["metrics"], "primary": a["primary"], "corrections": a["corrections"], "tools": a["tools"],
            "category": a["category"], "metric_defs": a.get("metric_defs") or [],
            "kind": a.get("kind") or kinds.DEFAULT, "files": a.get("files") or {}}   # what is installed, beside text
    changed = bool(cur) and cur["version"] != a["version"]
    if cur and is_accepted(con, name, json.loads(cur["spec"])) and not is_accepted(con, name, spec):
        con.execute("INSERT INTO commons_notices (text) VALUES (?)",
                    (f"The task of the skill {name} changed what it counts. Nothing is counted for it until you "
                     f"read the new list and accept it: `commonplace commons accept {name}`.",))
    con.execute("INSERT OR REPLACE INTO commons_assignments VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (a["assignment_id"], name, a["version"], a["chance"], a["start"], a["end"], a["text"], a["note"],
                 json.dumps(spec), cur["version"] if cur else None, 0 if changed else 1))
    con.commit()
    write_skill(con, name)
    return current(con, name, t)


# ---------- what a task counts, accepted by the member before anything is counted ----------
# A task's metrics are chosen by its designers (any community admin) and are computed on the member's own
# conversations, commands and file names. Only numbers leave the computer, but a well-chosen phrase turns a
# number into an answer ("did this person write X?"). So nothing is counted for a skill until the member has
# read what its task counts and accepted it here, and a change to that list stops the counting until they
# accept again.

def counting_hash(spec):
    what = {"metrics": spec.get("metrics") or [], "metric_defs": spec.get("metric_defs") or [],
            "corrections": spec.get("corrections") or []}
    return hashlib.sha256(json.dumps(what, sort_keys=True).encode()).hexdigest()


def is_accepted(con, name, spec):
    return con.execute("SELECT 1 FROM commons_accepted WHERE skill = ? AND spec_hash = ?",
                       (name, counting_hash(spec))).fetchone() is not None


def counted(con, name):
    """Lines saying, in plain words, what the task of this installed skill counts. None if not installed."""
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
        raise ServerError(f"the skill {name} is not installed here")
    con.execute("INSERT OR IGNORE INTO commons_accepted VALUES (?,?,?)",
                (name, counting_hash(json.loads(a["spec"])), db.now()))
    con.commit()


def install(con, name, skills_dir=None, accept_counting=True):
    """Install a skill from the commons: fetch the version the server drew and write it as SKILL.md.
    accept_counting: the person has read what the task counts (see counted) and agreed."""
    ensure(con)
    listed = {s["name"]: s for s in call(con, "/api/skills")["skills"]}
    if name not in listed:
        raise ServerError(f"no skill named {name} that you can see")
    s = listed[name]
    community = s["label"].split(":", 1)[1] if s["label"].startswith("community:") else PUBLIC
    folders = [Path(skills_dir) / name] if skills_dir else [d / name for d in skill_dirs()]
    description = " ".join((s.get("description") or f"Use for {s['category']}.").split())
    con.execute("INSERT OR REPLACE INTO commons_skills VALUES (?,?,?,?,?,?)",
                (name, community, s["category"], json.dumps([str(f) for f in folders]), db.now(), description))
    con.commit()
    if refresh(con, name) is None:
        con.execute("DELETE FROM commons_skills WHERE name = ?", (name,))
        con.commit()
        raise ServerError("the server gave no version for this skill")
    write_skill(con, name)
    if accept_counting:
        accept(con, name)
    return folders[0] if len(folders) == 1 else folders


def read_folder(folder):
    """A folder on this computer as an item to publish: its SKILL.md (front matter gives the name and the
    description) and every other text file under it. -> dict for /api/upload, without task, kind or label."""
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
    return {"name": fields.get("name") or folder.name, "description": fields.get("description", ""),
            "text": FRONT_RX.sub("", text).strip(), "files": files}


def publish(con, folder, task=None, kind=None, community=None, note=""):
    """Publish a folder as a new item (task given) or as a new version of the item with its name."""
    item = read_folder(folder)
    body = dict(item, note=note, pack=task, kind=kind,
                label=f"community:{community}" if community else (PUBLIC if task else None))
    return call(con, "/api/upload", body, timeout=20)


def install_collection(con, name, accept_counting=True):
    """Install every skill of a collection, and remember it so skills added later arrive too. -> the new ones."""
    ensure(con)
    got = call(con, f"/api/collection/{name}")
    have = {r["name"] for r in con.execute("SELECT name FROM commons_skills")}
    new = []
    for skill in got["skills"]:
        if skill not in have:
            install(con, skill, accept_counting=accept_counting)
            new.append(skill)
    con.execute("INSERT OR REPLACE INTO commons_collections VALUES (?,?,?)", (name, json.dumps(got["skills"]), db.now()))
    con.commit()
    return new


def sync_collections(con, every=86400):
    """At a session start, at most once a day: install the skills added to the collections installed here."""
    for c in con.execute("SELECT * FROM commons_collections WHERE synced < ?", (db.now() - every,)).fetchall():
        try:
            for skill in install_collection(con, c["name"], accept_counting=False):
                con.execute("INSERT INTO commons_notices (text) VALUES (?)",
                            (f"The collection {c['name']} has a new skill, now installed: {skill}. Nothing is "
                             f"counted for it until you run `commonplace commons accept {skill}`.",))
            con.commit()
        except ServerError:
            pass


def uninstall_collection(con, name):
    """Remove the collection, and its skills that no other installed collection holds."""
    ensure(con)
    row = con.execute("SELECT skills FROM commons_collections WHERE name = ?", (name,)).fetchone()
    if not row:
        raise ServerError(f"the collection {name} is not installed here")
    con.execute("DELETE FROM commons_collections WHERE name = ?", (name,))
    kept = set()
    for other in con.execute("SELECT skills FROM commons_collections").fetchall():
        kept |= set(json.loads(other["skills"]))
    gone = [s for s in json.loads(row["skills"]) if s not in kept]
    for s in gone:
        uninstall(con, s)
    con.commit()
    return gone


def uninstall(con, name):
    ensure(con)
    row = con.execute("SELECT folder FROM commons_skills WHERE name = ?", (name,)).fetchone()
    for folder in folders_of(row) if row else []:
        remove_written(folder)
        for leftover in (kinds.MAIN, MANIFEST):
            if (folder / leftover).exists():
                (folder / leftover).unlink()
        try:
            folder.rmdir()                # only when nothing else is left in it
        except OSError:
            pass
    con.execute("DELETE FROM commons_skills WHERE name = ?", (name,))
    con.commit()


def use(con, name, out=None):
    """Print the version this user has now (for a person to read; the assistant reads SKILL.md)."""
    out = out or sys.stdout
    a = refresh(con, name)
    if a is None:
        print("No version of this skill is stored on this computer.", file=out)
        return 1
    print(a["text"], file=out)
    return 0


def notices(con):
    """One line per installed skill whose version changed since the user was last told."""
    ensure(con)
    out = [r["text"] for r in con.execute("SELECT text FROM commons_notices ORDER BY id").fetchall()]
    con.execute("DELETE FROM commons_notices")
    for a in con.execute("SELECT * FROM commons_assignments WHERE noticed = 0").fetchall():
        what = f": {a['note']}" if a["note"] else ""
        out.append(f"The skill {a['skill']} changed to version {a['version'][:6]} for the coming week{what}. "
                   f"Read it with `commonplace commons use {a['skill']}`; remove it with "
                   f"`commonplace commons uninstall {a['skill']}`.")
        con.execute("UPDATE commons_assignments SET noticed = 1 WHERE assignment_id = ?", (a["assignment_id"],))
    con.commit()
    return out


# ---------- the full session log (this computer only) ----------

def on_record(con, record):
    """Called by the core for every record. Does nothing until a commons skill is installed."""
    if not enabled(con):
        return
    kind, sid = record["kind"], record.get("session")
    keep = None
    if kind == "session_start":
        keep = {"tool": record["tool"], "source": record.get("source")}
        for s in con.execute("SELECT name FROM commons_skills").fetchall():
            refresh(con, s["name"])
        sync_collections(con)
    elif kind == "prompt":
        keep = {"text": record.get("text") or ""}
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
    if kind in ("session_start", "session_end"):
        build_reports(con)
        if db.setting(con, "auto_send_reports"):
            send(con)
        if kind == "session_end" and db.setting(con, "sort_corrections"):
            sort_in_background(sid)


def log(con, session):
    return [{"ts": r["ts"], "kind": r["kind"], **json.loads(r["data"])} for r in con.execute(
        "SELECT * FROM session_log WHERE session = ? ORDER BY id", (session,))]


# ---------- metrics and reports ----------

def core_metrics(events, since):
    """Metrics any category can ask for, counted after the skill was first in use in the session."""
    after = [e for e in events if e["ts"] >= since]
    return {"prompts_after": sum(e["kind"] == "prompt" for e in after),
            "turns_after": sum(e["kind"] == "turn_end" for e in after),
            "shell_errors_after": sum(e["kind"] == "shell" and e.get("exit_code") not in (0, None) for e in after)}


def session_metrics(con, session, since, category, packs, defs=None, corrections=None):
    """Core metrics, the task's designed metrics (metricspec), and those of installed packs: a pack's
    metrics.py may define session_metrics(con, events, since, category) -> {name: number}."""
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
                out.update(fn(con, events, since, category) or {})
            except Exception as exc:
                db.log(con, "pack_error", session, pack=p.name, where="session_metrics", error=repr(exc)[:300])
    return out


def sessions_in_scope(con, since_ts):
    """(session, skill, assignment row, loaded, ts): every session started while a commons skill was
    installed, whether or not the assistant loaded the skill (so the share of sessions that load it can
    be reported). ts is when the skill was loaded, or the start of the session."""
    installed = {r["name"]: r["ts"] for r in con.execute("SELECT name, ts FROM commons_skills")}
    loads = {}
    for r in con.execute("SELECT * FROM session_log WHERE kind = 'skill' AND ts >= ? ORDER BY id", (since_ts,)):
        name = (json.loads(r["data"]).get("skill") or "").rpartition(":")[2]
        loads.setdefault((r["session"], name), r["ts"])
    out = []
    for r in con.execute("SELECT session, MIN(ts) ts FROM session_log WHERE kind = 'session_start' AND ts >= ?"
                         " GROUP BY session ORDER BY ts", (since_ts,)):
        for name, since in sorted(installed.items()):
            a = current(con, name, r["ts"])
            if a is None or r["ts"] < since - CLOCK_SLACK:
                continue
            loaded = (r["session"], name) in loads
            out.append((r["session"], name, a, loaded, loads.get((r["session"], name), r["ts"])))
    return out


def build_reports(con, packs=None, days=REBUILD_DAYS):
    """Build or rebuild the report of each recent session and skill. Only the fixed fields are written."""
    ensure(con)
    if packs is None:
        from . import packs as packs_mod
        packs = packs_mod.active()
    built = []
    for session, name, a, loaded, first in sessions_in_scope(con, db.now() - days * 86400):
        sk = con.execute("SELECT * FROM commons_skills WHERE name = ?", (name,)).fetchone()
        who = con.execute("SELECT pseudonym FROM commons_pseudonyms WHERE community = ?",
                          (sk["community"] if sk else PUBLIC,)).fetchone()
        if not sk or not who:
            continue
        spec = json.loads(a["spec"])
        if not is_accepted(con, name, spec):
            continue                                     # nothing is counted before the member accepts
        events = log(con, session)
        models = [e["model"] for e in events if e["kind"] == "model"]
        tools = [e["tool"] for e in events if e["kind"] == "session_start"]
        start = events[0]["ts"] if events else first
        corr = con.execute("SELECT counts FROM commons_corrections WHERE session = ? AND skill = ?",
                           (session, name)).fetchone()
        measured = session_metrics(con, session, first, spec["category"], packs, spec.get("metric_defs"),
                                   json.loads(corr["counts"]) if corr else None)
        allowed = {c["id"] for c in spec["corrections"]} | {"other"}
        body = {
            "format": FORMAT,
            "report_id": hashlib.sha256(f"{who['pseudonym']}\0{session}\0{name}".encode()).hexdigest()[:32],
            "pseudonym": who["pseudonym"], "skill": name, "version": a["version"],
            "assignment_id": a["assignment_id"],
            "day": datetime.datetime.fromtimestamp(start, datetime.timezone.utc).strftime("%Y-%m-%d"),
            "tool": tools[0] if tools else "unknown", "model": models[-1] if models else "",
            "model_group": model_group(models[-1] if models else None), "loaded": bool(loaded),
            "metrics": {k: measured[k] for k in spec["metrics"] if k in measured},
            "corrections": {k: v for k, v in (json.loads(corr["counts"]) if corr else {}).items() if k in allowed},
        }
        assert tuple(body) == REPORT_FIELDS
        old = con.execute("SELECT * FROM commons_reports WHERE report_id = ?", (body["report_id"],)).fetchone()
        text = json.dumps(body)
        if old is None:
            con.execute("INSERT INTO commons_reports (report_id, session, skill, body) VALUES (?,?,?,?)",
                        (body["report_id"], session, name, text))
        elif old["body"] != text:
            con.execute("UPDATE commons_reports SET body = ? WHERE report_id = ?", (text, body["report_id"]))
        built.append(body)
    con.commit()
    return built


def pending(con):
    """Reports never sent, or changed since they were sent (a late metric)."""
    ensure(con)
    return [json.loads(r["body"]) for r in con.execute("SELECT * FROM commons_reports ORDER BY rowid")
            if hashlib.sha256(r["body"].encode()).hexdigest() != r["sent_hash"]]


def send(con):
    """Send every pending report. -> (sent, failed)"""
    sent = failed = 0
    for body in pending(con):
        try:
            got = call(con, "/api/report", body)
        except ServerError:
            failed += 1
            continue
        con.execute("UPDATE commons_reports SET sent_hash = ?, sent_ts = ?, evidence = ? WHERE report_id = ?",
                    (hashlib.sha256(json.dumps(body).encode()).hexdigest(), db.now(),
                     int(bool(got.get("evidence"))), body["report_id"]))
        sent += 1
    con.commit()
    return sent, failed


# ---------- corrections, sorted on this computer ----------

SORT_PROMPT = """Below is a conversation between a user and an AI assistant, then a numbered list of kinds of correction.
Find every place where the user corrects the assistant: says something is wrong, missing, unsupported or must be redone.
A new request, a question out of curiosity or an approval is not a correction.
For each correction, give the kind from the list that fits it. Use "other" when none fits. Count each correction once.
Answer with JSON only: [{{"quote": "<the user's words, at most 20 words>", "id": "<kind id or other>"}}, ...]. Answer [] when there is none.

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
    """Run the sorting prompt with the user's own assistant. COMMONPLACE_SORT_CMD replaces the command
    (the prompt is appended as the last argument), for example a local model."""
    cmd = os.environ.get("COMMONPLACE_SORT_CMD")
    argv = (cmd.split() if cmd else ["claude", "-p", "--model", "haiku"]) + [prompt]
    env = {**os.environ, "COMMONPLACE_OFF": "1"}      # this call must not be logged as a session
    return subprocess.run(argv, capture_output=True, text=True, timeout=300, check=True,
                          cwd=tempfile.gettempdir(), env=env).stdout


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
            out.append({"quote": it["quote"][:300], "id": it.get("id") if it.get("id") in ids else "other"})
    return out


def sort_session(con, session, runner=_run_model):
    """Sort the corrections of one session for each commons skill in use in it. The quotes stay here;
    the report carries only one count per kind. -> {skill: counts}"""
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
        done[name] = counts
    con.commit()
    return done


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
    """The trace of one session and skill: the request, the answers the user refused with the objection,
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
    who = con.execute("SELECT p.pseudonym FROM commons_skills s JOIN commons_pseudonyms p ON p.community = s.community"
                      " WHERE s.name = ?", (name,)).fetchone()
    kept = answers[-1][0] if answers[-1][1] is None else None
    return {"trace_id": hashlib.sha256(f"{who['pseudonym']}\0{session}\0{name}\0trace".encode()).hexdigest()[:32],
            "pseudonym": who["pseudonym"], "skill": name, "version": a["version"], "ts": first, "request": request,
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
            call(con, "/api/trace", trace)
            sent += 1
        except ServerError:
            failed += 1
    return sent, failed


# ---------- command line ----------

USAGE = """commonplace commons <command>

login <url>            connect this computer to a commons server (confirm in your browser)
join <url> <token>     connect with a token made on the website (My page)
install <skill>        install a skill from the commons (its versions are served by the server, one per week);
                       shows what its task counts and asks you to accept (--yes accepts without asking)
accept <skill>         show what the skill's task counts now, and accept it
install --collection <name>     install every skill of a collection; skills added to it later arrive too
publish <folder> [--task T] [--kind K] [--community C] [--note N]
                       share a folder (its SKILL.md and the files beside it): a new item when --task is given,
                       else a new version of the item with the folder's name. Kinds: skill, standard, examples,
                       check
uninstall <skill>      (or --collection <name>)
search <words>         find skills by name, tags, description or text
collections            the collections you can see
list                   skills you can see on the server
status                 installed skills, the version you have now and until when
use <skill>            print the version you have now
preview                print exactly what would be sent
send                   send the pending reports
traces                 send full traces to your organisation's own server (off unless you turned it on)
sort [--session ID]    sort the corrections of a session into the category's list (uses your assistant)
corrections            what was counted, with your own words (never sent)
delete                 remove everything you sent from the server
"""


def ask_to_count(name, lines, out, yes=False, ask=None):
    """Show what the task counts in the member's sessions; True if they accept."""
    print(f"While {name} is installed, the plugin counts in your sessions, on this computer:", file=out)
    for line in lines or ["- nothing"]:
        print(line, file=out)
    print("Only these numbers are sent, and only when you send reports.", file=out)
    if yes:
        return True
    if ask is None and not sys.stdin.isatty():
        print(f"Not accepted yet: nothing is counted until you run `commonplace commons accept {name}`.", file=out)
        return False
    answer = (ask or input)("Accept? [y/N] ").strip().lower()
    if answer not in ("y", "yes"):
        print(f"Not accepted: nothing is counted. Accept later with `commonplace commons accept {name}`.", file=out)
        return False
    return True


def cli(con, argv, out=None):
    out = out or sys.stdout
    ensure(con)
    cmd, rest = (argv[0], argv[1:]) if argv else ("help", [])
    try:
        if cmd == "login" and len(rest) == 1:
            name = login(con, rest[0], out)
            print(f"Connected as {name}. Next: commonplace commons list, then commonplace commons install <skill>.",
                  file=out)
        elif cmd == "join" and len(rest) == 2:
            print(f"Connected. Your pseudonym on the public commons is {join(con, rest[0], rest[1])}.", file=out)
        elif cmd == "accept" and len(rest) == 1:
            lines = counted(con, rest[0])
            if lines is None:
                print(f"The skill {rest[0]} is not installed here.", file=out)
                return 1
            if ask_to_count(rest[0], lines, out, yes=False):
                accept(con, rest[0])
                print("Accepted. Reports for this skill are built from your next session.", file=out)
        elif cmd == "install" and rest and rest[0] == "--collection" and len(rest) in (2, 3):
            new = install_collection(con, rest[1], accept_counting=False)
            for skill in new:
                if ask_to_count(skill, counted(con, skill), out, yes="--yes" in rest):
                    accept(con, skill)
            print(f"Installed the collection {rest[1]}: " + (", ".join(new) if new else "nothing new") + ". Skills "
                  "added to it later are installed at the start of a session, once a day.", file=out)
        elif cmd == "uninstall" and len(rest) == 2 and rest[0] == "--collection":
            gone = uninstall_collection(con, rest[1])
            print(f"Removed the collection {rest[1]}" + (f" and {', '.join(gone)}." if gone else "."), file=out)
        elif cmd == "search" and rest:
            q = urllib.parse.quote(" ".join(rest))
            for s in call(con, f"/api/search?q={q}")["skills"][:20]:
                tags = " ".join("#" + t for t in s.get("tags") or [])
                print(f"{s['name']}  {tags}  {s['description']}", file=out)
        elif cmd == "collections":
            for c in call(con, "/api/collections")["collections"]:
                print(f"{c['name']}  {c['title']}  ({len(c['skills'])} skills: {', '.join(c['skills'])})", file=out)
        elif cmd == "publish" and rest:
            opts = dict(zip(rest[1::2], rest[2::2]))
            unknown = set(opts) - {"--task", "--kind", "--community", "--note"}
            if unknown or len(rest) % 2 == 0:
                print(USAGE, file=out)
                return 2
            got = publish(con, rest[0], opts.get("--task"), opts.get("--kind"), opts.get("--community"),
                          opts.get("--note", ""))
            said = {"active": "It is served now.", "pending": "It waits for an admin's review.",
                    "rejected": "It was refused."}.get(got["status"], got["status"])
            print(f"Published {got['skill']}, version {got['version'][:6]}. {said}", file=out)
            for finding in got.get("findings") or []:
                print(f"  {finding['level']}: {finding['what']} ({finding['where']})", file=out)
            return 1 if got["status"] == "rejected" else 0
        elif cmd == "install" and rest:
            yes = "--yes" in rest
            rest = [r for r in rest if r != "--yes"]
            folder = install(con, rest[0], rest[2] if len(rest) == 3 and rest[1] == "--dir" else None,
                             accept_counting=False)
            if ask_to_count(rest[0], counted(con, rest[0]), out, yes):
                accept(con, rest[0])
            where = folder if isinstance(folder, Path) else " and ".join(str(f) for f in folder)
            print(f"Installed {rest[0]} in {where}. Its text can change once a week; you will see a line "
                  "when it does. Reports are sent only after `commonplace settings auto_send_reports on`, "
                  "or by `commonplace commons send`.", file=out)
        elif cmd == "uninstall" and rest:
            uninstall(con, rest[0])
            print(f"Removed {rest[0]}.", file=out)
        elif cmd == "list":
            for s in call(con, "/api/skills")["skills"]:
                print(f"{s['name']}  [{s['category']}, {s['label']}, {s['versions']} versions]  {s['description']}",
                      file=out)
        elif cmd == "status":
            for s in con.execute("SELECT name FROM commons_skills ORDER BY name").fetchall():
                a = refresh(con, s["name"])
                until = datetime.datetime.fromtimestamp(a["end"]).strftime("%Y-%m-%d") if a else "?"
                print(f"{s['name']}: version {a['version'][:6] if a else '?'} until {until}"
                      + (f" ({a['note']})" if a and a["note"] else ""), file=out)
            for line in notices(con):
                print(line, file=out)
        elif cmd == "use" and rest:
            return use(con, rest[0], out)
        elif cmd == "preview":
            build_reports(con)
            todo = pending(con)
            print(json.dumps(todo, indent=2), file=out)
            print(f"{len(todo)} reports would be sent. Nothing else leaves this computer.", file=out)
        elif cmd == "send":
            build_reports(con)
            sent, failed = send(con)
            print(f"Sent {sent} reports." + (f" {failed} could not be sent and will be retried." if failed else ""),
                  file=out)
        elif cmd == "traces":
            if not db.setting(con, "send_traces"):
                print("Traces are off. They hold your requests and the assistant's answers in full. Turn them on "
                      "with `commonplace settings send_traces on`, only for a server your organisation runs.", file=out)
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
            build_reports(con)
            if db.setting(con, "auto_send_reports"):
                send(con)
        elif cmd == "corrections":
            for r in con.execute("SELECT * FROM commons_corrections ORDER BY ts").fetchall():
                for it in json.loads(r["items"]):
                    print(f"{r['skill']}  {it['id']}: {it['quote']}", file=out)
        elif cmd == "delete":
            got = call(con, "/api/delete", {})
            con.execute("UPDATE commons_reports SET sent_hash = NULL, sent_ts = NULL")
            con.commit()
            print(f"Deleted {got.get('deleted', 0)} reports from the server.", file=out)
        else:
            print(USAGE, file=out)
            return 0 if cmd == "help" else 2
    except ServerError as e:
        print(f"Not done: {e}", file=out)
        return 1
    return 0
