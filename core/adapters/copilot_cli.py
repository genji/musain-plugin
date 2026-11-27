#!/usr/bin/env python3
"""GitHub Copilot CLI adapter (user hooks in ~/.copilot/hooks/commonplace.json, written by
`commonplace setup copilot`). The hooks use the VS Code compatible event names, whose fields are
snake_case, the same shape as Claude Code's:

    SessionStart     -> session_start     UserPromptSubmit -> prompt
    SessionEnd       -> session_end       PostToolUse bash -> shell, any other tool -> tool
    Stop             -> turn_end (the assistant's text this turn, read from the transcript)

Copilot reads personal skills from ~/.copilot/skills and ~/.agents/skills and injects SKILL.md into the
context when it picks a skill; a skill counts as loaded when a tool reads its SKILL.md or the transcript
shows it. Built from the documented hook fields (docs.github.com, CLI hooks reference, read
27 November 2026); not yet run in Copilot.
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from commonplace import hookio, records  # noqa: E402

TOOL = "copilot_cli"
SHELLS = ("bash", "powershell")


def transcript_turn(path):
    """(assistant text since the last user message, model, skills named) from a JSON-lines transcript.
    The format is not documented; this reads the common shapes and gives up quietly otherwise."""
    text, model, skills = [], None, set()
    try:
        lines = Path(path).read_text().splitlines()
    except OSError:
        return "", None, set()
    entries = []
    for line in lines:
        try:
            entries.append(json.loads(line))
        except ValueError:
            pass
    start = 0
    for i, e in enumerate(entries):
        role = e.get("role") or e.get("type") or (e.get("message") or {}).get("role")
        if role in ("user", "user.message"):
            start = i
    for e in entries[start:]:
        role = e.get("role") or e.get("type") or (e.get("message") or {}).get("role")
        model = e.get("model") or (e.get("message") or {}).get("model") or model
        blob = " ".join(hookio.strings(e))
        for f in hookio.skill_folders(blob):
            skills.add(f)
        if role in ("assistant", "assistant.message"):
            content = e.get("content") or (e.get("message") or {}).get("content") or e.get("text")
            text.append(hookio.flatten(content))
    return "\n".join(t for t in text if t), model, skills


def to_records(payload):
    event = payload.get("hook_event_name")
    common = {"tool": TOOL, "session": payload.get("session_id"), "cwd": payload.get("cwd")}
    if event == "SessionStart":
        return [records.make("session_start", source=payload.get("source"), **common)]
    if event == "SessionEnd":
        return [records.make("session_end", **common)]
    if event == "UserPromptSubmit":
        return [records.make("prompt", text=payload.get("prompt") or "", **common)]
    if event == "Stop":
        text, model, skills = transcript_turn(payload["transcript_path"]) if payload.get("transcript_path") \
            else ("", None, set())
        extra = {"model": model} if model else {}
        out = [records.make("skill", folder=f, **common) for f in sorted(skills)]
        return out + [records.make("turn_end", text=text, tool_outputs=[], **common, **extra)]
    if event == "PostToolUse":
        name = payload.get("tool_name") or "unknown"
        tool_input = payload.get("tool_input") or {}
        if name in SHELLS:
            result = payload.get("tool_result") or {}
            output = result.get("text_result_for_llm") if isinstance(result, dict) else hookio.flatten(result)
            command = tool_input.get("command") if isinstance(tool_input, dict) else ""
            out = [records.make("skill", folder=f, **common) for f in hookio.skill_folders(command or "", common["cwd"])]
            return out + [records.make("shell", command=command or "", output=output or "", exit_code=None, **common)]
        return hookio.tool_records(name, tool_input, common)
    return []


def main():
    return hookio.run(to_records)


if __name__ == "__main__":
    sys.exit(main())
