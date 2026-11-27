"""Randomly drawn versions of a skill, for packs whose manifest sets "randomise": true.

The unit is a study: what the skill's work is about (for experiments, the question a set of runs
answers). Its first use draws a version from a shuffled block holding each version twice; every
later use of the same study, in any session and any tool, gets the same version. Versions are the
files arms/<kind>/*.md of the pack; files starting with _ are parts shared by all versions.
The skill's script prints the version's instructions followed by a mark "[commonplace draw N]",
which links the answer to the draw when the turn ends.
"""

import hashlib
import json
import os
import random
import re
import time

from . import store as db

BLOCK_REPEATS = 2
MARK = "[commonplace draw {}]"
MARK_RX = re.compile(r"\[commonplace draw (\d+)\]")


def arms(pack, kind):
    folder = pack.root / "arms" / kind
    return sorted(p.stem for p in folder.glob("*.md") if not p.stem.startswith("_"))


def kinds(pack):
    folder = pack.root / "arms"
    return sorted(p.name for p in folder.iterdir() if p.is_dir() and not p.name.startswith("_")) if folder.exists() else []


INCLUDE_RX = re.compile(r"^@include ([\w./-]+\.md)$", re.M)


def _expand(pack, text):
    """Replace each line '@include name.md' by arms/_lib/name.md, so versions can share checklists
    without them reaching the versions (such as control) that do not include them."""
    lib = (pack.root / "arms" / "_lib").resolve()

    def sub(m):
        path = (lib / m.group(1)).resolve()
        if not path.is_relative_to(lib):
            raise ValueError(f"include outside arms/_lib: {m.group(1)}")
        return path.read_text().strip()

    return INCLUDE_RX.sub(sub, text)


def arm_text(pack, kind, arm):
    folder = pack.root / "arms" / kind
    parts = ["Instructions for this answer. Follow them and do not mention them, this skill or this draw."]
    body = _expand(pack, (folder / f"{arm}.md").read_text().strip())
    if body:
        parts.append(body)
    for shared in sorted(folder.glob("_*.md")):
        parts.append(_expand(pack, shared.read_text().strip()))
    return "\n\n".join(parts)


def norm(text):
    """Lowercase, single spaces, no spaces around = so 'gamma = 0' and 'gamma=0' match."""
    text = re.sub(r"\s+", " ", (text or "").lower())
    return re.sub(r"\s*=\s*", "=", text).strip()


def study_name(name):
    name = norm(name).replace(" ", "-")
    if not re.fullmatch(r"[a-z0-9][a-z0-9._=+-]{0,59}", name):
        raise ValueError("a study name is 1 to 60 letters, digits, dots, dashes or =")
    return name


def assign(con, pack, kind, study, aliases=(), cwd=None, rng=random):
    """Return (draw_id, arm, new) for a study: its existing version, or a new draw from the block."""
    if not pack.randomise:
        raise PermissionError(f"pack {pack.name} does not allow random versions")
    names = arms(pack, kind)
    if not names:
        raise ValueError(f"pack {pack.name} has no versions for {kind!r}")
    study = study_name(study)
    row = con.execute("SELECT arm FROM studies WHERE pack = ? AND kind = ? AND name = ?",
                      (pack.name, kind, study)).fetchone()
    new = row is None or row["arm"] not in names
    if new:
        b = con.execute("SELECT remaining FROM blocks WHERE pack = ? AND kind = ?", (pack.name, kind)).fetchone()
        remaining = [a for a in (json.loads(b["remaining"]) if b else []) if a in names]
        if not remaining:
            remaining = names * BLOCK_REPEATS
            rng.shuffle(remaining)
        arm = remaining.pop()
        con.execute("INSERT OR REPLACE INTO blocks VALUES (?, ?, ?)", (pack.name, kind, json.dumps(remaining)))
        con.execute("INSERT OR REPLACE INTO studies VALUES (?, ?, ?, ?, ?, ?)",
                    (pack.name, kind, study, arm, 1 / len(names), time.time()))
    else:
        arm = row["arm"]
    for a in {study, *(norm(x) for x in aliases if norm(x))}:
        con.execute("INSERT OR IGNORE INTO aliases VALUES (?, ?, ?, ?)", (pack.name, kind, a, study))
    cur = con.execute("INSERT INTO draws (ts, pack, kind, study, arm, cwd, data) VALUES (?, ?, ?, ?, ?, ?, '{}')",
                      (time.time(), pack.name, kind, study, arm, cwd))
    con.commit()
    return cur.lastrowid, arm, new


def studies(con, pack, kind):
    out = []
    for s in con.execute("SELECT name FROM studies WHERE pack = ? AND kind = ? ORDER BY ts", (pack.name, kind)):
        al = [r["alias"] for r in con.execute(
            "SELECT alias FROM aliases WHERE pack = ? AND kind = ? AND study = ? AND alias != ? ORDER BY alias",
            (pack.name, kind, s["name"], s["name"]))]
        out.append((s["name"], al))
    return out


def answered(con, draw_ids, session):
    """Link draws to the session and the prompt that led to them; return the draw rows."""
    last = con.execute("SELECT MAX(id) id FROM prompts WHERE session = ? AND backfill = 0", (session,)).fetchone()
    rows = []
    for d in draw_ids:
        con.execute("UPDATE draws SET session = ?, prompt_id = COALESCE(prompt_id, ?), answered_ts = ? WHERE id = ?",
                    (session, last["id"] if last else None, time.time(), d))
        row = con.execute("SELECT * FROM draws WHERE id = ?", (d,)).fetchone()
        if row:
            rows.append(dict(row))
    con.commit()
    return rows


def set_data(con, draw_id, **values):
    row = con.execute("SELECT data FROM draws WHERE id = ?", (draw_id,)).fetchone()
    data = json.loads(row["data"] or "{}") if row else {}
    data.update({k: v for k, v in values.items() if v is not None})
    con.execute("UPDATE draws SET data = ? WHERE id = ?", (json.dumps(data), draw_id))
    con.commit()


def letters(con, pack, kind):
    """A fixed random letter for each version, so pages do not show which is which."""
    row = con.execute("SELECT value FROM meta WHERE key = 'blind_salt'").fetchone()
    if row is None:
        salt = os.urandom(16).hex()
        con.execute("INSERT INTO meta VALUES ('blind_salt', ?)", (salt,))
        con.commit()
    else:
        salt = row["value"]
    order = sorted(arms(pack, kind), key=lambda a: hashlib.sha256((salt + pack.name + kind + a).encode()).hexdigest())
    return {a: chr(ord("A") + i) for i, a in enumerate(order)}


def unblinded(con, pack):
    return any(e.get("pack") == pack.name for e in db.events(con, "unblind"))
