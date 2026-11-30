"""Where each session's inputs came from: a long-lived log kept on this computer, with no text in it.

Some questions only come up later ("does a skill for analysing results help more when the runs were launched
by a small open model?"). If the facts are not recorded when they happen, they are gone. So, from install, this
module keeps for every session: the tool, every model that answered, the project, the skills loaded, which files
it read or wrote and which commands it launched. Files and projects are kept as salted hashes: the log says
"this session read what that session wrote", never a path or a word of content.

Links: when a session reads a file whose content another session wrote, the two are linked ("file"). When it
reads a file no session wrote, but a command launched by an earlier session in the same project ran before the
file last changed, those are linked too ("job": the file is probably that command's output).

Nothing here is sent anywhere. upstream() gives the coarse summary a commons report may carry: for the sessions
this one built on, their model group, tool, how they are linked and how many days earlier they ran.
"""

import hashlib
import os
import re
import secrets
import shlex
import time

KEEP_DAYS = 730                  # two years
MAX_HASH_BYTES = 5 * 1024 * 1024        # bigger files: size and time stand in, so a hook never stalls a session
LINK_WINDOW_DAYS = 60            # a job launched more than this before a file changed is not its source
DIR_ENTRIES = 200

SCHEMA = """
CREATE TABLE IF NOT EXISTS prov_sessions (session TEXT PRIMARY KEY, tool TEXT, project TEXT, started REAL, ended REAL);
CREATE TABLE IF NOT EXISTS prov_models (session TEXT, model TEXT, first_ts REAL, PRIMARY KEY (session, model));
CREATE TABLE IF NOT EXISTS prov_skills (session TEXT, skill TEXT, ts REAL, PRIMARY KEY (session, skill));
CREATE TABLE IF NOT EXISTS prov_files (id INTEGER PRIMARY KEY, session TEXT, ts REAL, project TEXT, path TEXT,
    content TEXT, mtime REAL, op TEXT);
CREATE INDEX IF NOT EXISTS prov_files_content ON prov_files (content, op);
DROP INDEX IF EXISTS prov_files_session;
CREATE INDEX IF NOT EXISTS prov_files_by_session ON prov_files (session, path);
CREATE TABLE IF NOT EXISTS prov_jobs (id INTEGER PRIMARY KEY, session TEXT, ts REAL, project TEXT, program TEXT,
    command TEXT, exit_code INTEGER);
CREATE INDEX IF NOT EXISTS prov_jobs_project ON prov_jobs (project, ts);
CREATE TABLE IF NOT EXISTS prov_links (downstream TEXT, upstream TEXT, via TEXT, ts REAL,
    PRIMARY KEY (downstream, upstream, via));
"""

# programs whose name is worth keeping: they say what kind of work a command was, never what it was about
PROGRAMS = {"python", "python3", "sbatch", "srun", "salloc", "torchrun", "accelerate", "deepspeed", "bash", "sh",
            "make", "pytest", "jupyter", "papermill", "Rscript", "julia", "matlab", "docker", "apptainer",
            "singularity", "uv", "pip", "conda", "git", "latexmk", "pdflatex", "tensorboard", "wandb", "mlflow"}


def ensure(con):
    con.executescript(SCHEMA)
    if "skill_id" not in {c[1] for c in con.execute("PRAGMA table_info(prov_skills)")}:
        con.execute("ALTER TABLE prov_skills ADD COLUMN skill_id TEXT")    # which skill of a commons task


def commons_skill(con, name, ts):
    """The skill id the commons served for task `name` at `ts`, or None for a skill that is not a commons task."""
    try:
        if not con.execute("SELECT 1 FROM commons_tasks WHERE name = ?", (name,)).fetchone():
            return None
        r = con.execute("SELECT skill FROM commons_assignments WHERE task = ? AND start <= ? ORDER BY assignment_id"
                        " DESC LIMIT 1", (name, ts + 300)).fetchone()
    except Exception:                    # the commons tables do not exist until the first install
        return None
    return r[0] if r else None


def _salt(con):
    row = con.execute("SELECT value FROM meta WHERE key = 'provenance_salt'").fetchone()
    if row:
        return row[0]
    salt = secrets.token_hex(16)
    con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('provenance_salt', ?)", (salt,))
    return salt


def _h(con, text):
    return hashlib.sha256((_salt(con) + "\0" + text).encode("utf-8", "replace")).hexdigest()[:24]


def project_root(cwd):
    """The git root above cwd, else cwd itself."""
    if not cwd:
        return ""
    d = os.path.abspath(cwd)
    while True:
        if os.path.exists(os.path.join(d, ".git")):
            return d
        up = os.path.dirname(d)
        if up == d:
            return os.path.abspath(cwd)
        d = up


def content_hash(path):
    """(sha256 of the file's bytes or None, its mtime or None). Directories: (None, latest mtime inside)."""
    try:
        st = os.stat(path)
    except OSError:
        return None, None
    if os.path.isdir(path):
        latest = st.st_mtime
        try:
            with os.scandir(path) as it:
                for i, entry in enumerate(it):
                    if i >= DIR_ENTRIES:
                        break
                    try:
                        latest = max(latest, entry.stat().st_mtime)
                    except OSError:
                        pass
        except OSError:
            pass
        return None, latest
    if st.st_size > MAX_HASH_BYTES:
        return f"size:{st.st_size}:{int(st.st_mtime)}", st.st_mtime
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
    except OSError:
        return None, st.st_mtime
    return h.hexdigest()[:32], st.st_mtime


def paths_in(command, cwd):
    """Existing files and folders a shell command names (python analyse.py runs/ -> analyse.py, runs/)."""
    try:
        tokens = shlex.split(command or "", posix=True)
    except ValueError:
        tokens = (command or "").split()
    out = []
    for t in tokens[:64]:
        if t.startswith("-") and "=" in t:
            t = t.split("=", 1)[1]
        if not t or t.startswith("-") or len(t) > 400 or re.search(r"[|&;<>$`*?]", t):
            continue
        p = t if os.path.isabs(t) else os.path.join(cwd or "", t)
        if cwd or os.path.isabs(t):
            if os.path.exists(p):
                out.append(os.path.normpath(p))
    return out


def program(command):
    try:
        first = shlex.split(command or "")[:2]
    except ValueError:
        first = (command or "").split()[:2]
    for word in first:
        name = os.path.basename(word)
        if name in PROGRAMS:
            return name
    return "other"


def _file(con, sid, ts, project, path, op):
    """Note that a session read or wrote a file. The same file, unchanged, read again by the same session is kept
    once. -> (content hash, mtime, new)"""
    digest, mtime = content_hash(path)
    ph = _h(con, path)
    if con.execute("SELECT 1 FROM prov_files WHERE session = ? AND path = ? AND op = ? AND content IS ?",
                   (sid, ph, op, digest)).fetchone():
        return digest, mtime, False
    con.execute("INSERT INTO prov_files (session, ts, project, path, content, mtime, op) VALUES (?,?,?,?,?,?,?)",
                (sid, ts, project, ph, digest, mtime, op))
    return digest, mtime, True


def _read(con, sid, ts, project, path):
    digest, mtime, new = _file(con, sid, ts, project, path, "read")
    if not new:                                      # already linked when first read
        return
    linked = False
    if digest:
        for r in con.execute("SELECT DISTINCT session FROM prov_files WHERE content = ? AND op = 'write' AND session != ?",
                             (digest, sid)).fetchall():
            con.execute("INSERT OR IGNORE INTO prov_links VALUES (?,?,?,?)", (sid, r[0], "file", ts))
            linked = True
    if not linked and mtime:
        job = con.execute("SELECT session FROM prov_jobs WHERE project = ? AND session != ? AND ts <= ? AND ts >= ?"
                          " ORDER BY ts DESC LIMIT 1",
                          (project, sid, mtime, mtime - LINK_WINDOW_DAYS * 86400)).fetchone()
        if job:
            con.execute("INSERT OR IGNORE INTO prov_links VALUES (?,?,?,?)", (sid, job[0], "job", ts))


def on_record(con, record):
    """Called by the engine for every record, whether or not a commons task is installed."""
    ensure(con)
    kind, sid, ts = record.get("kind"), record.get("session") or "", record["ts"]
    project = _h(con, project_root(record.get("cwd")))
    con.execute("INSERT OR IGNORE INTO prov_sessions VALUES (?,?,?,?,NULL)",
                (sid, record.get("tool") or "unknown", project, ts))
    if record.get("model"):
        con.execute("INSERT OR IGNORE INTO prov_models VALUES (?,?,?)", (sid, record["model"], ts))
    if kind == "skill":
        name = record.get("name") or record.get("skill") or os.path.basename(record.get("folder") or "") or "?"
        con.execute("INSERT OR IGNORE INTO prov_skills (session, skill, ts, skill_id) VALUES (?,?,?,?)",
                    (sid, name, ts, commons_skill(con, name, ts)))
    elif kind == "tool" and record.get("path"):
        path = os.path.normpath(record["path"] if os.path.isabs(record["path"])
                                else os.path.join(record.get("cwd") or "", record["path"]))
        if record.get("edit"):
            _file(con, sid, ts, project, path, "write")
        else:
            _read(con, sid, ts, project, path)
    elif kind == "shell":
        command = record.get("command") or ""
        for path in paths_in(command, record.get("cwd")):
            _read(con, sid, ts, project, path)
        con.execute("INSERT INTO prov_jobs (session, ts, project, program, command, exit_code) VALUES (?,?,?,?,?,?)",
                    (sid, ts, project, program(command), _h(con, command), record.get("exit_code")))
    elif kind == "session_end":
        con.execute("UPDATE prov_sessions SET ended = ? WHERE session = ?", (ts, sid))
        cutoff = time.time() - KEEP_DAYS * 86400
        for table, col in (("prov_files", "ts"), ("prov_jobs", "ts"), ("prov_links", "ts"), ("prov_skills", "ts"),
                           ("prov_models", "first_ts"), ("prov_sessions", "started")):
            con.execute(f"DELETE FROM {table} WHERE {col} < ?", (cutoff,))


def forget(con):
    """Erase the whole log. -> how many sessions it held."""
    ensure(con)
    n = con.execute("SELECT COUNT(*) FROM prov_sessions").fetchone()[0]
    for t in ("prov_sessions", "prov_models", "prov_skills", "prov_files", "prov_jobs", "prov_links"):
        con.execute(f"DELETE FROM {t}")
    con.commit()
    return n


def models(con, session):
    return [r[0] for r in con.execute("SELECT model FROM prov_models WHERE session = ? ORDER BY first_ts", (session,))]


UPSTREAM_STEPS = 3
UPSTREAM_ITEMS = 10


def model_name(model):
    """A model's name as a report may carry it: the public name, with characters outside the server's list dropped."""
    return re.sub(r"[^A-Za-z0-9_.:/ -]", "", model or "")[:80]


def task_skills(con, session, space=None):
    """The commons skills a session loaded, as [{task, skill}]. Skills of the person's own are left out (their
    names are theirs), and so are tasks of another space than `space` (a community's task names stay in it)."""
    out = []
    for r in con.execute("SELECT skill, skill_id FROM prov_skills WHERE session = ? AND skill_id IS NOT NULL"
                         " ORDER BY ts", (session,)):
        if space is not None:
            try:
                c = con.execute("SELECT community FROM commons_tasks WHERE name = ?", (r[0],)).fetchone()
            except Exception:
                c = None
            if not c or c[0] != space:
                continue
        out.append({"task": r[0], "skill": r[1]})
    return out[:3]


def upstream(con, session, group_of, limit=UPSTREAM_ITEMS, steps=UPSTREAM_STEPS, space=None):
    """The sessions this one built on, and the ones those built on, up to `steps` steps back, as a report may
    carry them: [{model_group, model, tool, via, days, step, skills}], nearest step first, then newest. At most
    `limit`. skills: the commons tasks and skills that session loaded. No ids, paths or names other than the
    model's public name and commons task names."""
    ensure(con)
    me = con.execute("SELECT started FROM prov_sessions WHERE session = ?", (session,)).fetchone()
    my_start = me["started"] if me else time.time()
    out, seen, visited, frontier = [], set(), {session}, [session]
    for step in range(1, steps + 1):
        nxt = []
        for down in frontier:
            for r in con.execute("SELECT l.upstream, l.via, s.tool, s.started FROM prov_links l JOIN prov_sessions s"
                                 " ON s.session = l.upstream WHERE l.downstream = ? ORDER BY s.started DESC", (down,)):
                if r["upstream"] not in visited:
                    visited.add(r["upstream"])
                    nxt.append(r["upstream"])
                days = max(0, int((my_start - (r["started"] or 0)) // 86400))
                skills = task_skills(con, r["upstream"], space)
                for m in models(con, r["upstream"]) or [""]:
                    item = {"model_group": group_of(m) if m else "unknown", "model": model_name(m),
                            "tool": r["tool"] or "unknown", "via": r["via"], "days": min(days, 365), "step": step,
                            "skills": skills}
                    key = repr(item)
                    if key not in seen:
                        seen.add(key)
                        out.append(item)
        frontier = nxt
    return out[:limit]


def activity(con, session):
    """What kind of work the session did, as counts: {files_read, files_written, jobs: {program: count}}."""
    ensure(con)
    count = {op: con.execute("SELECT COUNT(DISTINCT path) FROM prov_files WHERE session = ? AND op = ?",
                             (session, op)).fetchone()[0] for op in ("read", "write")}
    jobs = {r[0]: r[1] for r in con.execute("SELECT program, COUNT(*) FROM prov_jobs WHERE session = ?"
                                            " GROUP BY program ORDER BY program", (session,))}
    return {"files_read": min(count["read"], 99999), "files_written": min(count["write"], 99999),
            "jobs": {k: min(v, 99999) for k, v in jobs.items()}}


def summary(con, start, end, group_of):
    """Every session that started in [start, end), as counts only: sessions per tool and model group, and links
    per (earlier model group, later model group, via). This covers sessions without any task."""
    ensure(con)
    sessions, links = {}, {}
    for r in con.execute("SELECT session, tool FROM prov_sessions WHERE started >= ? AND started < ?", (start, end)):
        groups = sorted({group_of(m) for m in models(con, r["session"])}) or ["unknown"]
        for g in groups:
            key = (r["tool"] or "unknown", g)
            sessions[key] = sessions.get(key, 0) + 1
        for l in con.execute("SELECT upstream, via FROM prov_links WHERE downstream = ?", (r["session"],)):
            ups = sorted({group_of(m) for m in models(con, l["upstream"])}) or ["unknown"]
            for u in ups:
                for g in groups:
                    key = (u, g, l["via"])
                    links[key] = links.get(key, 0) + 1
    return {"sessions": [{"tool": t, "model_group": g, "n": n} for (t, g), n in sorted(sessions.items())],
            "links": [{"from": u, "to": g, "via": v, "n": n} for (u, g, v), n in sorted(links.items())]}


TABLES = ("prov_sessions", "prov_models", "prov_skills", "prov_files", "prov_jobs", "prov_links")


def export(con):
    """The whole log and its salt, for an encrypted backup."""
    ensure(con)
    out = {"salt": _salt(con), "tables": {}}
    for t in TABLES:
        cols = [c[1] for c in con.execute(f"PRAGMA table_info({t})") if c[1] != "id"]
        out["tables"][t] = {"cols": cols, "rows": [list(r) for r in
                                                   con.execute(f"SELECT {', '.join(cols)} FROM {t}")]}
    return out


def merge(con, data):
    """Add a backup's rows to this computer's log. A log restored onto an empty computer takes its salt, so later
    sessions here link to the earlier ones. -> sessions added"""
    ensure(con)
    before = con.execute("SELECT COUNT(*) FROM prov_sessions").fetchone()[0]
    if not before:      # a reinstall: same paths, so keep hashing them the same way
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('provenance_salt', ?)", (data["salt"],))
    # Otherwise each computer keeps its salt. Content hashes are not salted, so "this session read what that
    # session wrote" still links across computers; job links need the same project, which is per computer anyway.
    for t in TABLES:
        part = data["tables"].get(t) or {}
        cols = [c for c in part.get("cols") or [] if c in
                {c[1] for c in con.execute(f"PRAGMA table_info({t})")} and c != "id"]
        if not cols:
            continue
        idx = [part["cols"].index(c) for c in cols]
        for row in part.get("rows") or []:
            vals = [row[i] for i in idx]
            if t in ("prov_files", "prov_jobs"):        # no natural key: skip a row already here
                where = " AND ".join(f"{c} IS ?" for c in cols)
                if con.execute(f"SELECT 1 FROM {t} WHERE {where}", vals).fetchone():
                    continue
                con.execute(f"INSERT INTO {t} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", vals)
            else:
                con.execute(f"INSERT OR IGNORE INTO {t} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                            vals)
    con.commit()
    return con.execute("SELECT COUNT(*) FROM prov_sessions").fetchone()[0] - before
