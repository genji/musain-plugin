"""Which skill was loaded and which version: a hash of its whole folder, and the closest earlier
version as its parent (from hashes of its lines, so no skill text is kept)."""

import hashlib
import json
from pathlib import Path

from . import store as db
from .packs import by_plugin


def split_name(raw):
    """'plugin:skill' -> ('plugin', 'skill'); a bare name -> (None, 'skill')."""
    raw = (raw or "").strip().lstrip("/")
    plugin, _, name = raw.rpartition(":")
    return (plugin or None), (name or None)


SKILL_PLACES = (".claude/skills", ".agents/skills", ".gemini/skills", ".codex/skills")


def skill_dir(plugin, name, cwd=None, packs=None, folder=None):
    """The folder a tool loads this skill from, and where it lives (plugin, project or personal).

    A plugin skill is always called with its plugin's prefix, so an edited personal copy under
    ~/.claude/skills with the same name is a different skill from the plugin's original. Tools that
    name skills without a plugin (Gemini, Codex) give the bare name or the folder they read.
    """
    if folder is not None:
        folder = Path(folder)
        if not (folder / "SKILL.md").exists():
            return None, None
        if any(folder.resolve().is_relative_to(p.root.resolve()) for p in packs or []):
            return folder, "plugin"
        return folder, "project" if cwd and folder.resolve().is_relative_to(Path(cwd).resolve()) else "personal"
    pack = by_plugin(packs or [], plugin)
    if pack and (pack.root / "skills" / name / "SKILL.md").exists():
        return pack.root / "skills" / name, "plugin"
    if plugin:
        found = [p.parent for p in (Path.home() / ".claude" / "plugins").glob(f"**/skills/{name}/SKILL.md")
                 if f"/{plugin}/" in str(p)]
        return (max(found, key=lambda d: d.stat().st_mtime), "plugin") if found else (None, "plugin")
    for base, origin in ((Path(cwd) if cwd else None, "project"), (Path.home(), "personal")):
        for place in SKILL_PLACES if base else ():
            if (base / place / name / "SKILL.md").exists():
                return base / place / name, origin
    return None, None


def pack_of_skill(name, packs, folder=None):
    """The pack that ships this skill, for tools that name skills without their plugin."""
    for p in packs or []:
        f = p.root / "skills" / (name or "")
        if (f / "SKILL.md").exists() and (folder is None or Path(folder).resolve() == f.resolve()):
            return p
    return None


def folder_hash(folder):
    """Short hash of every file in the skill's folder, so an edit to a script or reference counts too."""
    if folder is None:
        return None
    h = hashlib.sha256()
    try:
        for f in sorted(folder.rglob("*")):
            rel = f.relative_to(folder)
            if f.is_file() and not any(part.startswith(".") or part == "__pycache__" for part in rel.parts):
                h.update(str(rel).encode() + b"\0" + f.read_bytes() + b"\0")
    except OSError:
        return None
    return h.hexdigest()[:12]


def line_hashes(folder):
    """Hashes of each non-blank line of the skill's files: enough to measure how close two versions are, without keeping text."""
    out = set()
    for f in sorted(folder.rglob("*")):
        rel = f.relative_to(folder)
        if f.is_file() and not any(part.startswith(".") or part == "__pycache__" for part in rel.parts):
            for line in f.read_text(errors="replace").splitlines():
                if line.strip():
                    out.add(hashlib.sha256(f"{rel}\0{line.strip()}".encode()).hexdigest()[:10])
    return out


def installed_copies(name, packs=None):
    """Every installed folder holding a skill of this bare name: packs, other plugins, personal."""
    folders = [p.root / "skills" / name for p in packs or []] + [Path.home() / ".claude" / "skills" / name]
    folders += [p.parent for p in (Path.home() / ".claude" / "plugins").glob(f"**/skills/{name}/SKILL.md")]
    return [f for f in folders if (f / "SKILL.md").exists()]


def register(con, skill, name, version, origin, folder, min_similarity=0.3, packs=None):
    """Remember a version the first time it is seen, with the closest earlier version as its parent.

    Returns (parent, similarity). Candidates are versions already seen under the same bare name,
    plus the copies installed now, so a personal edit of a plugin skill finds the plugin's original
    even if the original was never loaded.
    """
    row = con.execute("SELECT parent, similarity FROM skill_versions WHERE version = ?", (version,)).fetchone()
    if row:
        return row["parent"], row["similarity"]
    for other in installed_copies(name, packs):
        v = folder_hash(other)
        if v and v != version and not con.execute("SELECT 1 FROM skill_versions WHERE version = ?", (v,)).fetchone():
            con.execute("INSERT INTO skill_versions (version, skill, bare, origin, first_ts, lines) VALUES (?,?,?,?,?,?)",
                        (v, name, name, "installed", db.now(), json.dumps(sorted(line_hashes(other)))))
    mine = line_hashes(folder)
    best, best_sim = None, 0.0
    for r in con.execute("SELECT version, lines FROM skill_versions WHERE bare = ? AND version != ?", (name, version)):
        theirs = set(json.loads(r["lines"]))
        sim = len(mine & theirs) / len(mine | theirs) if mine | theirs else 0.0
        if sim > best_sim:
            best, best_sim = r["version"], sim
    parent, sim = (best, round(best_sim, 3)) if best_sim >= min_similarity else (None, None)
    con.execute("INSERT INTO skill_versions (version, skill, bare, origin, first_ts, lines, parent, similarity)"
                " VALUES (?,?,?,?,?,?,?,?)", (version, skill, name, origin, db.now(), json.dumps(sorted(mine)), parent, sim))
    return parent, sim


def active_skills(con, session):
    rows = db.events(con, "skill_loaded")
    return sorted({f"{e['skill']}@{e.get('version') or '?'}" for e in rows if e["session"] == session})
