"""`commonplace setup <tool>`: add the plugin's hooks to a tool's own settings, for tools without a plugin store.

    commonplace setup codex | cursor | copilot | gemini      add the hooks (a copy of the old file is kept)
    commonplace setup <tool> --remove                         take them out again
    commonplace setup claude                                  Claude Code uses the plugin instead; prints how

Each hook runs `python3 <core>/adapters/<tool>.py`, which writes records to the store on this computer.
Hooks the person added themselves are kept: only entries that run a commonplace adapter are replaced.
Also writes ~/.local/bin/commonplace, so the `commonplace` command works in a terminal.
"""

import datetime
import json
import os
import shutil
import stat
import sys
from pathlib import Path

from . import CORE_ROOT

# event -> (timeout in the tool's unit, matcher or None)
TOOLS = {
    "codex": {"adapter": "codex_cli.py", "file": "{codex}/hooks.json", "unit": 1, "shape": "nested",
              "events": {"SessionStart": (20, None), "UserPromptSubmit": (10, None), "PostToolUse": (10, None),
                         "Stop": (20, None), "SessionEnd": (3, None)}},
    "gemini": {"adapter": "gemini_cli.py", "file": "{home}/.gemini/settings.json", "unit": 1000, "shape": "nested",
               "events": {"SessionStart": (20, None), "BeforeAgent": (10, None), "AfterTool": (10, ".*"),
                          "AfterAgent": (20, None), "SessionEnd": (20, None)}},
    "cursor": {"adapter": "cursor.py", "file": "{home}/.cursor/hooks.json", "unit": 1, "shape": "cursor",
               "events": {"sessionStart": (20, None), "sessionEnd": (20, None), "beforeSubmitPrompt": (10, None),
                          "afterAgentResponse": (20, None), "afterShellExecution": (10, None),
                          "afterFileEdit": (10, None), "postToolUse": (10, None)}},
    "copilot": {"adapter": "copilot_cli.py", "file": "{copilot}/hooks/commonplace.json", "unit": 1, "shape": "copilot",
                "events": {"SessionStart": (20, None), "SessionEnd": (20, None), "UserPromptSubmit": (10, None),
                           "PostToolUse": (10, None), "Stop": (20, None)}},
}
NAMES = {"codex": "Codex", "gemini": "Gemini CLI", "cursor": "Cursor", "copilot": "GitHub Copilot CLI"}
MARK = "/adapters/"          # every command this file writes runs <core>/adapters/<tool>.py
CLAUDE = """Claude Code installs the hooks through its plugin store:

  claude plugin marketplace add genji/commonplace-plugin
  claude plugin install commonplace@commonplace

Then start a session once (type hi, then /exit) and run: commonplace commons login <server address>"""


def config_path(tool, home=None):
    home = Path(home or os.path.expanduser("~"))
    codex = os.environ.get("CODEX_HOME") or str(home / ".codex")
    copilot = os.environ.get("COPILOT_HOME") or str(home / ".copilot")
    return Path(TOOLS[tool]["file"].format(home=home, codex=codex, copilot=copilot))


def command(tool, python=None, core=None):
    python = python or sys.executable or "python3"
    return f'"{python}" "{Path(core or CORE_ROOT) / "adapters" / TOOLS[tool]["adapter"]}"'


def ours(entry):
    """Does this hook entry (in any of the shapes) run a commonplace adapter?"""
    text = json.dumps(entry)
    return MARK in text and any(t["adapter"] in text for t in TOOLS.values())


def entry(tool, event, cmd):
    timeout, matcher = TOOLS[tool]["events"][event]
    timeout *= TOOLS[tool]["unit"]
    shape = TOOLS[tool]["shape"]
    if shape == "nested":
        e = {"hooks": [{"type": "command", "command": cmd, "timeout": timeout}]}
        if matcher:
            e = {"matcher": matcher, **e}
        return e
    if shape == "cursor":
        return {"command": cmd, "timeout": timeout}
    return {"type": "command", "bash": cmd, "timeoutSec": timeout}


def backup(path):
    if path.exists():
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        copy = path.with_name(f"{path.name}.before-commonplace-{stamp}")
        shutil.copy2(path, copy)
        return copy
    return None


def apply(tool, home=None, remove=False, python=None, core=None):
    """Add (or, with remove=True, take out) the hooks. -> (settings file, backup copy or None)."""
    path = config_path(tool, home)
    data = {}
    if path.exists():
        text = path.read_text().strip()
        try:
            data = json.loads(text) if text else {}
        except ValueError:
            raise SystemExit(f"{path} is not valid JSON; fix it or move it away, then run this again")
    if not isinstance(data, dict):
        raise SystemExit(f"{path} does not hold a JSON object; fix it or move it away, then run this again")
    hooks = data.get("hooks") or {}
    for event in list(hooks):
        if isinstance(hooks[event], list):
            hooks[event] = [h for h in hooks[event] if not ours(h)]
            if not hooks[event]:
                del hooks[event]
    if not remove:
        cmd = command(tool, python, core)
        for event in TOOLS[tool]["events"]:
            hooks.setdefault(event, []).append(entry(tool, event, cmd))
    if TOOLS[tool]["shape"] in ("cursor", "copilot"):
        data.setdefault("version", 1)
    data["hooks"] = hooks
    if not hooks:
        del data["hooks"]
    copy = backup(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if remove and TOOLS[tool]["shape"] == "copilot" and not data.get("hooks"):
        path.unlink(missing_ok=True)          # the file is ours alone
    else:
        path.write_text(json.dumps(data, indent=2) + "\n")
    return path, copy


def install_command(home=None, core=None):
    """~/.local/bin/commonplace -> (path, is that folder on PATH)."""
    home = Path(home or os.path.expanduser("~"))
    path = home / ".local" / "bin" / "commonplace"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'#!/bin/sh\nexec python3 "{Path(core or CORE_ROOT) / "cp.py"}" "$@"\n')
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    on_path = str(path.parent) in os.environ.get("PATH", "").split(os.pathsep)
    return path, on_path


def cli(argv, out=None, home=None):
    out = out or sys.stdout
    if not argv or argv[0] not in list(TOOLS) + ["claude"]:
        print(__doc__, file=out)
        return 0 if not argv else 2
    tool, remove = argv[0], "--remove" in argv[1:]
    if tool == "claude":
        print(CLAUDE, file=out)
        return 0
    path, copy = apply(tool, home, remove)
    if remove:
        print(f"Removed the commonplace hooks from {path}." + (f" The old file is in {copy}." if copy else ""),
              file=out)
        return 0
    cmd, on_path = install_command(home)
    print(f"Added the commonplace hooks to {path}." + (f" The old file is in {copy}." if copy else ""), file=out)
    if tool == "codex":
        print("Codex asks you to trust new hooks: open Codex, type /hooks and trust the commonplace ones.", file=out)
    if tool == "cursor":
        print("Restart Cursor so it reads the new hooks.", file=out)
    print(f"The command `commonplace` is in {cmd}." + ("" if on_path else
          f" That folder is not on your PATH: add `export PATH=\"$HOME/.local/bin:$PATH\"` to your shell's "
          f"startup file, or type {cmd} in full."), file=out)
    print("Next: commonplace commons login <server address>", file=out)
    return 0
