"""What the core does with each record, then hands it to the packs that read that kind.

A failing pack never stops the others or the session: its error is logged as an event.
"""

import os
import stat
from pathlib import Path

from . import CORE_ROOT, packs as packs_mod, skills, store as db, versions

AUTO_SEND_HOURS = 24


def install_launcher():
    """Write <data>/bin/musain so skills in any pack, for any tool, can reach the core's commands (and
    <data>/bin/commonplace, the old name, which skills written before the rename still call), and
    ~/.local/bin/musain so the person can type `musain` in a terminal (Claude Code installs no command)."""
    path = db.data_dir() / "bin" / "musain"
    body = f'#!/bin/sh\nexec python3 "{CORE_ROOT / "cp.py"}" "$@"\n'
    targets = [path, path.with_name("commonplace")]
    if not os.environ.get("MUSAIN_DATA"):   # the person's own store (tests set MUSAIN_DATA): also put `musain` where
        cmd = Path(os.path.expanduser("~")) / ".local" / "bin" / "musain"   # a terminal finds it, as setup does
        try:
            if not cmd.exists() or "cp.py" in cmd.read_text():   # never replace another program of that name
                targets.append(cmd)
        except OSError:
            pass
    for p in targets:
        try:
            if not p.exists() or p.read_text() != body:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(body)
                p.chmod(p.stat().st_mode | stat.S_IXUSR)
        except OSError:
            pass
    return path


def dispatch(con, record, packs, fn_name="on_record", *args):
    for p in packs:
        if fn_name == "on_record" and record["kind"] not in p.records:
            continue
        fn = p.fn(fn_name)
        if fn is None:
            continue
        try:
            fn(con, *(args or (record,)))
        except Exception as exc:  # one pack must not break the others
            db.log(con, "pack_error", record.get("session"), pack=p.name, where=fn_name, error=repr(exc)[:300])
            if os.environ.get("MUSAIN_DEBUG"):
                raise


def environment(packs):
    facts = {}
    for p in packs:
        fn = p.fn("environment")
        if fn:
            try:
                facts.update(fn())
            except Exception:
                pass
    return facts


def maintain(con, session, packs):
    for p in packs:
        fn = p.fn("maintain")
        if fn:
            try:
                fn(con, session)
            except Exception as exc:
                db.log(con, "pack_error", session, pack=p.name, where="maintain", error=repr(exc)[:300])


def ensure_schemas(con, packs):
    for p in packs:
        schema = getattr(p.module, "SCHEMA", None) if p.module else None
        if schema:
            db.ensure(con, schema)


def handle(con, record, packs=None, auto_send=None):
    packs = packs_mod.active(record.get("session")) if packs is None else packs
    ensure_schemas(con, packs)
    kind, sid = record["kind"], record.get("session")

    if kind == "session_start":
        install_launcher()
        db.log(con, "session_start", sid, tool=record["tool"], source=record.get("source"), **environment(packs))
        maintain(con, sid, packs)
    elif kind == "session_end":
        db.log(con, "session_end", sid, tool=record["tool"])
        maintain(con, sid, packs)
        packs_mod.forget_old_sessions()
        if auto_send:
            auto_send(con)
    elif kind == "prompt":
        if any(p.wants_prompts for p in packs):
            cur = con.execute("INSERT OR IGNORE INTO prompts (ts, session, cwd, tool, text) VALUES (?, ?, ?, ?, ?)",
                              (record["ts"], sid, record.get("cwd"), record["tool"], record.get("text") or ""))
            record = {**record, "prompt_id": cur.lastrowid if cur.rowcount else None}
    elif kind == "skill":
        plugin, name, given = record.get("plugin"), record.get("name"), record.get("folder")
        if given and not name:
            name = Path(given).name
        if not name:
            return
        folder, origin = skills.skill_dir(plugin, name, record.get("cwd"), packs, folder=given)
        if not plugin and origin in (None, "plugin"):
            # Tools without plugin prefixes: a project or personal copy wins, else the pack shipping it.
            pack = skills.pack_of_skill(name, packs, given)
            if pack:
                plugin, folder, origin = pack.plugin, pack.root / "skills" / name, "plugin"
        skill, version = (f"{plugin}:{name}" if plugin else name), skills.folder_hash(folder)
        parent = sim = None
        if version:
            parent, sim = skills.register(con, skill, name, version, origin, folder, packs=packs)
        db.log(con, "skill_loaded", sid, skill=skill, version=version, origin=origin, parent=parent,
               similarity=sim, tool=record["tool"])
        record = {**record, "skill": skill, "version": version}
    elif kind == "shell":
        # A skill's version mark seen in a shell output waits for the end of the turn, for tools whose
        # turn_end carries no tool outputs.
        for m in versions.MARK_RX.findall(record.get("output") or ""):
            con.execute("INSERT OR IGNORE INTO pending_marks VALUES (?, ?)", (sid, int(m)))
    elif kind == "turn_end":
        ids = {int(m) for out in record.get("tool_outputs") or [] for m in versions.MARK_RX.findall(out or "")}
        ids |= {r[0] for r in con.execute("SELECT draw_id FROM pending_marks WHERE session = ?", (sid,))}
        con.execute("DELETE FROM pending_marks WHERE session = ?", (sid,))
        ids = sorted(ids)
        for draw in versions.answered(con, ids, sid) if ids else []:
            try:
                pack = packs_mod.by_name(packs, draw["pack"])
            except KeyError:
                continue
            dispatch(con, record, [pack], "on_answer", draw, record.get("text") or "")
    dispatch(con, record, packs)
    con.commit()
    try:
        from . import provenance
        provenance.on_record(con, record)
        con.commit()
    except Exception as exc:  # nor must the provenance log
        db.log(con, "provenance_error", sid, error=repr(exc)[:300])
        con.commit()
        if os.environ.get("MUSAIN_DEBUG"):
            raise
    try:
        from . import commons
        commons.on_record(con, record)
    except Exception as exc:  # the commons must not break the session either
        db.log(con, "commons_error", sid, error=repr(exc)[:300])
        con.commit()
        if os.environ.get("MUSAIN_DEBUG"):
            raise


def active_skills(con, session):
    return skills.active_skills(con, session)
