"""Skill packs. A pack is a folder holding:

    musain-pack.json   manifest (below)
    skills/<name>/SKILL.md  its skills
    metrics.py              optional functions the core calls (all optional):
        SCHEMA                      SQL for the pack's own tables
        on_record(con, record)      every record whose kind is in the manifest's "records"
        on_answer(con, draw, text)  an answer written with a randomly drawn version (randomise packs)
        maintain(con, session)      at session start and end (poll a cluster, re-read files, ...)
        environment()               yes/no facts about this machine, logged at session start
        setup(con)                  yes/no facts sent with the counts (keys declared in the manifest)
        export_rows(con)            rows of counts to send (metrics declared in the manifest)
        report(con, out)            the person's own numbers, as text
        page(con, sub, named)       an HTML section for the local page
        cli(con, argv)              `musain <pack> ...` subcommands used by the pack's skills
    arms/<kind>/*.md        versions of a skill, when "randomise" is true
    register.py + hooks/    tells the core the pack is installed in this session (see active())

Manifest fields: name, plugin (the tool's plugin name), description, skills, records (kinds it
reads), prompts (true to store what the person types), randomise (true to allow random versions),
export: {metrics: [...], setup: {key: label}, row_fields: {field: max}}.
Adding a skill with its metric = adding one pack folder; the core does not change.
"""

import importlib.util
import json
import os
import re
import sys
import time
from pathlib import Path


MANIFEST = "musain-pack.json"
OLD_MANIFEST = "commonplace-pack.json"       # packs written before the rename
MAX_DEPTH = 6


class Pack:
    def __init__(self, root, manifest):
        self.root = Path(root)
        self.manifest = manifest
        self.name = manifest["name"]
        self._module = None

    def __repr__(self):
        return f"Pack({self.name!r}, {str(self.root)!r})"

    @property
    def plugin(self):
        return self.manifest.get("plugin")

    @property
    def records(self):
        return set(self.manifest.get("records", []))

    @property
    def randomise(self):
        return bool(self.manifest.get("randomise"))

    @property
    def wants_prompts(self):
        return bool(self.manifest.get("prompts"))

    @property
    def export(self):
        return self.manifest.get("export") or {}

    @property
    def module(self):
        """The pack's metrics.py, imported once, with the pack folder importable for its helpers."""
        if self._module is None:
            path = self.root / "metrics.py"
            if not path.exists():
                self._module = False
            else:
                if str(self.root) not in sys.path:
                    sys.path.insert(0, str(self.root))
                spec = importlib.util.spec_from_file_location(f"cp_pack_{self.name.replace('-', '_')}", path)
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                self._module = mod
        return self._module or None

    def fn(self, name):
        return getattr(self.module, name, None) if self.module else None


def _manifests(root, depth=0):
    root = Path(root)
    for name in (MANIFEST, OLD_MANIFEST):
        if (root / name).is_file():
            yield root / name
            return
    if depth >= MAX_DEPTH:
        return
    try:
        children = sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")
                          and p.name not in ("node_modules", "__pycache__", "skills"))
    except OSError:
        return
    for child in children:
        yield from _manifests(child, depth + 1)


def env_roots():
    return [Path(p) for p in os.environ.get("MUSAIN_PACKS", "").split(os.pathsep) if p]


def discover(roots):
    """Packs under the given folders (an explicit list: a pack on disk is not a pack in use)."""
    found = {}
    for root in roots:
        if not Path(root).exists():
            continue
        for m in _manifests(root):
            try:
                manifest = json.loads(m.read_text())
            except (OSError, ValueError):
                continue
            name = manifest.get("name")
            if not name:
                continue
            if name in found and found[name].root != m.parent:
                # Several installed copies (plugin caches keep old versions): keep the newest.
                if root != found[name]._from or m.stat().st_mtime <= next(_manifests(found[name].root)).stat().st_mtime:
                    continue
            p = Pack(m.parent, manifest)
            p._from = root
            found[name] = p
    return list(found.values())


def by_name(packs, name):
    for p in packs:
        if p.name == name:
            return p
    raise KeyError(f"no pack named {name!r}; installed: {sorted(x.name for x in packs)}")


def by_plugin(packs, plugin):
    for p in packs:
        if plugin and p.plugin == plugin:
            return p
    return None


SESSION_RX = re.compile(r"[A-Za-z0-9_.-]{1,100}")
REGISTER_WAIT = 1.0


def _sessions_dir():
    from . import store
    return store.data_dir() / "sessions"


def _registered(folder):
    out = []
    for f in sorted(Path(folder).glob("*.json")):
        try:
            root = Path(json.loads(f.read_text())["root"])
            out.append(Pack(root, json.loads((root / MANIFEST).read_text())))
        except (OSError, ValueError, KeyError):
            continue
    return out


def active(session=None, wait=False):
    """The packs in use: those listed in MUSAIN_PACKS (tools without plugins, tests), else those
    whose own plugin registered itself for this session (Claude Code, see each pack's register.py).
    At session start the packs' hooks run alongside the core's, so it waits briefly for them, then
    falls back to the latest session's packs. Without a session (the command line), latest session.
    """
    roots = env_roots()
    if roots:
        return discover(roots)
    base = _sessions_dir()
    if session and SESSION_RX.fullmatch(session):
        deadline = time.time() + (REGISTER_WAIT if wait else 0)
        while True:
            found = _registered(base / session)
            if found or time.time() >= deadline:
                break
            time.sleep(0.05)
        if found:
            return found
    try:
        folders = sorted((d for d in base.iterdir() if d.is_dir() and d.name != session),
                         key=lambda d: d.stat().st_mtime, reverse=True)
    except OSError:
        return []
    for d in folders:
        found = _registered(d)
        if found:
            return found
    return []


def forget_old_sessions(days=30):
    cutoff = time.time() - days * 86400
    try:
        for d in _sessions_dir().iterdir():
            if d.is_dir() and d.stat().st_mtime < cutoff:
                for f in d.iterdir():
                    f.unlink()
                d.rmdir()
    except OSError:
        pass
