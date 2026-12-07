"""What every adapter shares: read the hook's JSON, pick the packs, hand the record to the core.

An adapter never changes the prompt and never breaks the session: any error is swallowed and it exits 0.

The records every adapter produces, whatever the tool (made with record()):

A record is a dict with "kind", "tool", "session", "cwd", "ts" and the fields below.
Records are handed to the core and the packs in memory; only what a pack chooses to keep is stored.

session_start  source (startup, resume, ...)
session_end
prompt         text: what the person typed (stored only if an installed pack asks for prompts)
skill          plugin, name, or folder: a skill was loaded (tools without plugins give the bare name or folder)
shell          command, output, exit_code: a shell command ran
turn_end       text: the assistant's text this turn; tool_outputs: tool output strings, if the tool has them
               (marks in shell outputs are also picked up from the shell records)
tool           name: any tool call; path: the file it touched, if any; edit: true when it changed that file

Any record may also carry "model": the name of the model answering in this session, when the tool gives it.
"""

import json
import os
import re
import sys
import time

from . import engine, export, packs as packs_mod, store as db
from .skills import split_name  # noqa: F401  (the adapters take it from here)

SKILL_FILE_RX = re.compile(r"""(?:^|[\s'"=])((?:~|/|\.{1,2}/)?[^\s'"]*?/skills/[^/\s'"]+)/SKILL\.md""")


def flatten(value):
    """Any tool response (string, dict, list of parts) as text."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(flatten(v) for v in value)
    if isinstance(value, dict):
        if value.get("type") == "text" and "text" in value:
            return str(value["text"])
        keys = [k for k in ("stdout", "stderr", "output", "error", "llmContent", "returnDisplay", "content", "text")
                if value.get(k)]
        return "\n".join(flatten(value[k]) for k in keys)
    return str(value)


def response_text(tool_response):
    """(text, exit code) of a shell tool response, whatever its shape."""
    code = None
    if isinstance(tool_response, dict):
        code = tool_response.get("exit_code", tool_response.get("exitCode"))
    return flatten(tool_response), code


def skill_folders(command, cwd=None):
    """Skill folders a shell command reads (tools that load a skill by reading its SKILL.md)."""
    out = []
    for raw in SKILL_FILE_RX.findall(command or ""):
        path = os.path.expanduser(raw)
        if not os.path.isabs(path) and cwd:
            path = os.path.join(cwd, path)
        out.append(os.path.normpath(path))
    return out


PATH_KEYS = ("file_path", "path", "target_file", "filePath", "notebook_path", "absolute_path", "file")
EDIT_NAMES = {"edit", "write", "multiedit", "notebookedit", "create", "apply_patch", "write_file", "replace",
              "str_replace", "edit_file", "search_replace", "delete", "notebook_edit"}
PATCH_FILE_RX = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$", re.M)


def strings(value, depth=0):
    """Every string inside a tool's input, for spotting a SKILL.md path whatever the field is called."""
    if depth > 4:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in strings(v, depth + 1)]
    if isinstance(value, list):
        return [s for v in value for s in strings(v, depth + 1)]
    return []


KINDS = ("session_start", "session_end", "prompt", "skill", "shell", "turn_end", "tool")


def record(kind, tool, session=None, cwd=None, **fields):
    if kind not in KINDS:
        raise ValueError(f"unknown record kind {kind!r}")
    return {"kind": kind, "tool": tool, "session": session, "cwd": cwd, "ts": time.time(), **fields}


def tool_records(name, tool_input, common, edit=None):
    """Records for one tool call of any tool: a "tool" record per file it touched (or one with no path),
    plus a "skill" record when it read a skill's SKILL.md (tools that load a skill by reading the file)."""
    tool_input = tool_input if isinstance(tool_input, dict) else {"value": tool_input}
    edits = (name or "").lower() in EDIT_NAMES if edit is None else edit
    paths = [tool_input[k] for k in PATH_KEYS if isinstance(tool_input.get(k), str) and tool_input.get(k)]
    if (name or "").lower() == "apply_patch":
        paths += PATCH_FILE_RX.findall(" ".join(strings(tool_input)))
    cwd = common.get("cwd")
    paths = [os.path.normpath(p if os.path.isabs(p) or not cwd else os.path.join(cwd, p)) for p in paths]
    out = [record("tool", name=name or "unknown", path=p, edit=edits, **common) for p in paths] or \
          [record("tool", name=name or "unknown", path=None, edit=False, **common)]
    seen = set()
    for text in strings(tool_input) + paths:
        candidates = skill_folders(text, cwd)
        if text.endswith("SKILL.md") and not edits:
            candidates.append(os.path.dirname(os.path.normpath(text)))
        for f in candidates:
            if f not in seen and not edits:
                seen.add(f)
                out.append(record("skill", folder=f, **common))
    return out


def handle(records, con, packs=None, session=None, starting=False):
    if packs is None:
        packs = packs_mod.active(session, wait=starting)
    for record in records:
        engine.handle(con, record, packs, auto_send=lambda c: export.auto_send(c, packs))


def run(to_records, stdout=None, notices=False):
    """Hook entry point: to_records(payload) -> list of records. Prints stdout (some tools want JSON).
    With notices=True, a session start prints {"systemMessage": ...} when a commons skill changed version,
    which Claude Code shows to the user."""
    try:
        if not os.environ.get("MUSAIN_OFF"):
            payload = json.load(sys.stdin)
            records = to_records(payload)
            if records:
                con = db.connect()
                try:
                    handle(records, con, session=records[0].get("session"),
                           starting=records[0]["kind"] == "session_start")
                    if notices and stdout is None and records[0]["kind"] == "session_start":
                        from . import commons
                        lines = commons.notices(con)
                        if lines:
                            stdout = json.dumps({"systemMessage": "\n".join(lines)})
                finally:
                    con.close()
    except Exception as exc:  # never break the session
        if os.environ.get("MUSAIN_DEBUG"):
            print(f"musain hook error: {exc!r}", file=sys.stderr)
    if stdout is not None:
        print(stdout)
    return 0
