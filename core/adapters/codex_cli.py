#!/usr/bin/env python3
"""Codex CLI adapter (hooks in ~/.codex/hooks.json or config.toml; see core/adapters/README.md).

    SessionStart -> session_start     UserPromptSubmit -> prompt
    SessionEnd   -> session_end       PostToolUse Bash -> shell, plus skill when it reads a SKILL.md
    Stop         -> turn_end          PostToolUse other tools (apply_patch, MCP, ...) -> tool


Codex loads a skill by reading its SKILL.md; there is no skill tool, so a skill counts as loaded when a
shell command reads that file (inferred from the docs, not yet seen in a real session). Packs come from
COMMONPLACE_PACKS. Built from the documented hook fields; not yet run against a real Codex session.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from commonplace import hookio, records  # noqa: E402

TOOL = "codex_cli"


def to_records(payload):
    event = payload.get("hook_event_name")
    common = {"tool": TOOL, "session": payload.get("session_id"), "cwd": payload.get("cwd")}
    if isinstance(payload.get("model"), str) and payload["model"]:
        common["model"] = payload["model"]
    if event == "SessionStart":
        return [records.make("session_start", source=payload.get("source"), **common)]
    if event == "SessionEnd":
        return [records.make("session_end", **common)]
    if event == "UserPromptSubmit":
        return [records.make("prompt", text=payload.get("prompt") or "", **common)]
    if event == "Stop":
        return [records.make("turn_end", text=payload.get("last_assistant_message") or "", tool_outputs=[], **common)]
    if event == "PostToolUse" and payload.get("tool_name") in ("Bash", "shell", "exec_command"):
        command = (payload.get("tool_input") or {}).get("command") or ""
        if isinstance(command, list):
            command = " ".join(map(str, command))
        output, code = hookio.response_text(payload.get("tool_response"))
        out = [records.make("skill", folder=f, **common) for f in hookio.skill_folders(command, common["cwd"])]
        return out + [records.make("shell", command=command, output=output, exit_code=code, **common)]
    if event == "PostToolUse":
        return hookio.tool_records(payload.get("tool_name"), payload.get("tool_input"), common)
    return []


def main():
    return hookio.run(to_records)


if __name__ == "__main__":
    sys.exit(main())
