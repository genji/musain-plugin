#!/usr/bin/env python3
"""Gemini CLI adapter (hooks in ~/.gemini/settings.json; see core/adapters/README.md).

    SessionStart -> session_start     BeforeAgent -> prompt
    SessionEnd   -> session_end       AfterTool run_shell_command -> shell, activate_skill -> skill,
                                      any other tool -> tool (write_file and replace count as edits)
    AfterAgent   -> turn_end (prompt_response)

Gemini reads the hook's stdout as JSON, so this prints {}. Packs come from COMMONPLACE_PACKS.
Built from the documented hook fields; not yet run against a real Gemini session.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from commonplace import hookio, records  # noqa: E402

TOOL = "gemini_cli"


def to_records(payload):
    event = payload.get("hook_event_name")
    common = {"tool": TOOL, "session": payload.get("session_id"), "cwd": payload.get("cwd")}
    tool_input = payload.get("tool_input") or {}
    if event == "SessionStart":
        return [records.make("session_start", source=payload.get("source"), **common)]
    if event == "SessionEnd":
        return [records.make("session_end", **common)]
    if event == "BeforeAgent":
        return [records.make("prompt", text=payload.get("prompt") or "", **common)]
    if event == "AfterAgent":
        return [records.make("turn_end", text=payload.get("prompt_response") or "", tool_outputs=[], **common)]
    if event == "AfterTool" and payload.get("tool_name") == "activate_skill":
        plugin, name = hookio.split_name(tool_input.get("name"))
        return [records.make("skill", plugin=plugin, name=name, **common)]
    if event == "AfterTool" and payload.get("tool_name") == "run_shell_command":
        output, code = hookio.response_text(payload.get("tool_response"))
        return [records.make("shell", command=tool_input.get("command") or "", output=output, exit_code=code,
                             **common)]
    if event == "AfterTool":
        return hookio.tool_records(payload.get("tool_name"), tool_input, common)
    return []


def main():
    return hookio.run(to_records, stdout="{}")


if __name__ == "__main__":
    sys.exit(main())
