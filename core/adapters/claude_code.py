#!/usr/bin/env python3
"""Claude Code adapter: turns each hook's JSON into a common record for the core.

    SessionStart -> session_start     UserPromptSubmit -> prompt
    SessionEnd   -> session_end       PostToolUse Skill -> skill, Bash -> shell, any tool -> tool
    Stop         -> turn_end (the assistant's text and tool outputs since the last typed prompt)

It never changes the prompt and never breaks the session: any error is swallowed and it exits 0.
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from commonplace import hookio, records  # noqa: E402
from commonplace.hookio import response_text, split_name  # noqa: E402,F401

TOOL = "claude_code"


def this_turn(transcript_path):
    """(assistant text, tool outputs) since the last prompt the person typed."""
    entries = []
    with open(transcript_path) as f:
        for line in f:
            try:
                entries.append(json.loads(line))
            except ValueError:
                pass
    start = 0
    for i, e in enumerate(entries):
        c = (e.get("message") or {}).get("content")
        if e.get("type") == "user" and not e.get("isMeta") and isinstance(c, str):
            start = i
    text, outputs = [], []
    this_turn.model = None
    for e in entries[start:]:
        if e.get("type") == "assistant" and (e.get("message") or {}).get("model"):
            this_turn.model = e["message"]["model"]
        c = (e.get("message") or {}).get("content")
        for b in c if isinstance(c, list) else []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_result":
                inner = b.get("content")
                outputs.append(inner if isinstance(inner, str) else " ".join(
                    x.get("text", "") for x in inner or [] if isinstance(x, dict)))
            elif b.get("type") == "text" and e.get("type") == "assistant":
                text.append(b.get("text", ""))
    return "\n".join(text), outputs


def _model(value):
    """The model's name, whether the hook gives a string or an object with an id."""
    if isinstance(value, dict):
        value = value.get("id") or value.get("display_name")
    return value if isinstance(value, str) and value else None


def to_record(payload):
    event = payload.get("hook_event_name")
    common = {"tool": TOOL, "session": payload.get("session_id"), "cwd": payload.get("cwd")}
    if event == "SessionStart":
        return records.make("session_start", source=payload.get("source"), model=_model(payload.get("model")),
                            **common)
    if event == "SessionEnd":
        return records.make("session_end", **common)
    if event == "UserPromptSubmit":
        return records.make("prompt", text=payload.get("prompt") or "", **common)
    if event == "Stop":
        text, outputs = this_turn(payload["transcript_path"]) if payload.get("transcript_path") else ("", [])
        return records.make("turn_end", text=text, tool_outputs=outputs,
                            model=getattr(this_turn, "model", None) if payload.get("transcript_path") else None,
                            **common)
    if event == "PostToolUse":
        tool_input = payload.get("tool_input") or {}
        if payload.get("tool_name") == "Skill":
            plugin, name = split_name(tool_input.get("skill") or tool_input.get("command") or tool_input.get("name"))
            return records.make("skill", plugin=plugin, name=name, **common)
        if payload.get("tool_name") == "Bash":
            output, code = response_text(payload.get("tool_response"))
            return records.make("shell", command=tool_input.get("command") or "", output=output, exit_code=code,
                                **common)
        return records.make("tool", name=payload.get("tool_name") or "unknown",
                            path=next((tool_input[k] for k in hookio.PATH_KEYS if isinstance(tool_input.get(k), str)),
                                      None),
                            edit=(payload.get("tool_name") or "").lower() in hookio.EDIT_NAMES, **common)
    return None


def handle(payload, con, packs=None):
    record = to_record(payload)
    if record is not None:
        hookio.handle([record], con, packs, record.get("session"), record["kind"] == "session_start")


def main():
    return hookio.run(lambda payload: [r for r in [to_record(payload)] if r], notices=True)


if __name__ == "__main__":
    sys.exit(main())
