"""The common records every adapter produces, whatever the tool.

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

import time

KINDS = ("session_start", "session_end", "prompt", "skill", "shell", "turn_end", "tool")


def make(kind, tool, session=None, cwd=None, **fields):
    if kind not in KINDS:
        raise ValueError(f"unknown record kind {kind!r}")
    return {"kind": kind, "tool": tool, "session": session, "cwd": cwd, "ts": time.time(), **fields}
