#!/usr/bin/env python3
"""Cursor adapter (user hooks in ~/.cursor/hooks.json, written by `commonplace setup cursor`).

    sessionStart       -> session_start     beforeSubmitPrompt -> prompt
    sessionEnd         -> session_end       afterAgentResponse -> turn_end (the assistant's final text)
    afterShellExecution -> shell            postToolUse        -> tool, plus skill when it reads a SKILL.md
    afterFileEdit      -> tool (an edit)

Cursor gives the model's name in every payload. Cursor reads skills from ~/.agents/skills and
~/.cursor/skills (and also from ~/.claude/skills and ~/.codex/skills). It loads a skill by reading its
SKILL.md, so a read of that file counts as loading it. beforeSubmitPrompt must answer {"continue": true}.
Built from the documented hook fields (cursor.com/docs/hooks, read 27 November 2026); not yet run in Cursor.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from commonplace import hookio, records  # noqa: E402

TOOL = "cursor"


def to_records(payload):
    event = payload.get("hook_event_name")
    roots = payload.get("workspace_roots") or []
    common = {"tool": TOOL, "session": payload.get("conversation_id") or payload.get("session_id"),
              "cwd": payload.get("cwd") or (roots[0] if roots else None)}
    if isinstance(payload.get("model"), str) and payload["model"]:
        common["model"] = payload["model"]
    if event == "sessionStart":
        return [records.make("session_start", source=payload.get("composer_mode"), **common)]
    if event == "sessionEnd":
        return [records.make("session_end", **common)]
    if event == "beforeSubmitPrompt":
        return [records.make("prompt", text=payload.get("prompt") or "", **common)]
    if event == "afterAgentResponse":
        return [records.make("turn_end", text=payload.get("text") or "", tool_outputs=[], **common)]
    if event == "afterShellExecution":
        output = payload.get("output") or ""
        code = payload.get("exit_code", payload.get("exitCode"))
        return [records.make("shell", command=payload.get("command") or "", output=output, exit_code=code,
                             **common)]
    if event == "afterFileEdit" and payload.get("file_path"):
        return [records.make("tool", name="Write", path=payload["file_path"], edit=True, **common)]
    if event == "postToolUse":
        name = payload.get("tool_name") or "unknown"
        if name == "Shell":            # counted by afterShellExecution, which carries the output
            return []
        if name == "Write":            # counted by afterFileEdit, which carries the path
            return []
        return hookio.tool_records(name, payload.get("tool_input"), common)
    return []


def main():
    # beforeSubmitPrompt must allow the prompt; the other events used here accept any JSON object.
    return hookio.run(to_records, stdout='{"continue": true}')


if __name__ == "__main__":
    sys.exit(main())
