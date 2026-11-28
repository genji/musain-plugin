"""Metrics that a community designs in the browser, computed on each member's computer.

A metric is a small JSON object built from one of the building blocks below. The server checks it with
validate(); the plugin computes it with compute() on the session log kept on the computer. Only the
resulting number leaves the computer. Every block counts what happened AFTER the skill was first loaded
in the session (or after the session started, when the tool does not say when a skill loads).

Building blocks ("kind"):
  user_messages        messages the person typed; optional phrases to match (count of matching messages)
  assistant_messages   the assistant's answers; optional phrases to match
  last_user_message    1 if the last message the person typed matches the phrases, else 0
  tool_calls           tool calls; optional list of tool names (any tool when empty)
  shell_commands       shell commands; optional phrases to match; outcome any | failed | succeeded
  files_edited         distinct files edited; optional file patterns such as *.tex or paper/*
  minutes              minutes from the skill loading to the last event of the session
  corrections          corrections sorted into the area's list on the computer; optional one kind
  pack                 a number computed by an installed pack's own code (platform areas only)

Phrases match whole words, ignoring case ("why" matches "Why?" but not "whyever"). Regular expressions are
not accepted: some take hours on a short message, and no check can tell all of those apart, so an area could
hang the server or every member's computer. An older stored area loses its "re:" patterns when read, and
the plugin matches every phrase it receives as plain words, never as a pattern.
"""

import fnmatch
import re

KINDS = {
    "user_messages": "Messages you type",
    "assistant_messages": "Answers from the assistant",
    "last_user_message": "Your last message matches",
    "tool_calls": "Tool calls",
    "shell_commands": "Shell commands",
    "files_edited": "Files edited",
    "minutes": "Minutes of work",
    "corrections": "Corrections",
    "pack": "Computed by a pack",
}
NAME_RX = re.compile(r"[a-z][a-z0-9_]{1,39}")
OUTCOMES = ("any", "failed", "succeeded")
MAX_PHRASES = 60
MAX_PHRASE = 200


class Invalid(ValueError):
    pass


def _phrases(value, where, strict=True):
    if value is None:
        return []
    if isinstance(value, str):
        value = [p for p in (x.strip() for x in value.splitlines()) if p]
    if not isinstance(value, list) or len(value) > MAX_PHRASES:
        raise Invalid(f"{where}: at most {MAX_PHRASES} phrases")
    out = []
    for p in value:
        if not isinstance(p, str) or not p.strip() or len(p) > MAX_PHRASE:
            raise Invalid(f"{where}: each phrase is 1 to {MAX_PHRASE} characters")
        p = p.strip()
        if p.startswith("re:"):
            if strict:
                raise Invalid(f"{where}: patterns (re:...) are not accepted; write the words as phrases, one per "
                              "line, such as: that's wrong")
            continue                                   # an older stored area: its pattern is dropped
        out.append(p)
    return out


def validate(defs, allow_pack=False, corrections=(), strict=True):
    """-> a clean list of metric definitions, or raises Invalid with a reason a person can act on.
    strict=False reads a stored area: what newer rules refuse is dropped instead of refused."""
    if not isinstance(defs, list) or not defs:
        raise Invalid("an area needs at least one metric")
    if len(defs) > 20:
        raise Invalid("an area has at most 20 metrics")
    seen, out = set(), []
    kinds = {c["id"] for c in corrections}
    for i, d in enumerate(defs, 1):
        if isinstance(d, str):                     # older areas listed only the names of pack metrics
            d = {"name": d, "kind": "pack"}
        if not isinstance(d, dict):
            raise Invalid(f"metric {i} is not an object")
        name, kind = d.get("name"), d.get("kind")
        where = f"metric {name or i}"
        if not isinstance(name, str) or not NAME_RX.fullmatch(name):
            raise Invalid(f"{where}: a name is 2 to 40 lowercase letters, digits or _, starting with a letter")
        if name in seen:
            raise Invalid(f"{where}: two metrics have this name")
        seen.add(name)
        if kind not in KINDS:
            raise Invalid(f"{where}: unknown kind {kind!r}")
        if kind == "pack" and not allow_pack:
            raise Invalid(f"{where}: only platform areas may use a pack's own code")
        clean = {"name": name, "kind": kind, "label": str(d.get("label") or name.replace("_", " "))[:80],
                 "better": "lower" if d.get("better") == "lower" else "higher"}
        if kind in ("user_messages", "assistant_messages", "last_user_message", "shell_commands"):
            clean["phrases"] = _phrases(d.get("phrases"), where, strict)
            if kind == "last_user_message" and not clean["phrases"]:
                raise Invalid(f"{where}: give the phrases the last message should match")
        if kind == "shell_commands":
            clean["outcome"] = d.get("outcome") if d.get("outcome") in OUTCOMES else "any"
        if kind == "tool_calls":
            tools = d.get("tools") or []
            if isinstance(tools, str):
                tools = [t.strip() for t in re.split(r"[,\n]", tools) if t.strip()]
            if not isinstance(tools, list) or not all(isinstance(t, str) and len(t) <= 60 for t in tools):
                raise Invalid(f"{where}: tools is a list of tool names")
            clean["tools"] = tools[:30]
        if kind == "files_edited":
            globs = d.get("files") or []
            if isinstance(globs, str):
                globs = [g.strip() for g in re.split(r"[,\n]", globs) if g.strip()]
            if not isinstance(globs, list) or not all(isinstance(g, str) and len(g) <= 120 for g in globs):
                raise Invalid(f"{where}: files is a list of patterns such as *.tex")
            clean["files"] = globs[:30]
        if kind == "corrections":
            only = d.get("only") or None
            if only is not None and only not in kinds | {"other"}:
                raise Invalid(f"{where}: {only!r} is not in the area's list of corrections")
            clean["only"] = only
        out.append(clean)
    return out


def describe(d):
    """One plain sentence saying what the metric counts, for the website."""
    k = d["kind"]
    ph = d.get("phrases") or []
    shown = ", ".join(f'"{p}"' for p in ph[:4]) + (f" and {len(ph) - 4} more" if len(ph) > 4 else "")
    if k == "user_messages":
        return f"Messages you type that contain {shown}" if ph else "Messages you type"
    if k == "assistant_messages":
        return f"Answers from the assistant that contain {shown}" if ph else "Answers from the assistant"
    if k == "last_user_message":
        return f"1 when your last message contains {shown}, else 0"
    if k == "tool_calls":
        return "Tool calls" + (f" to {', '.join(d['tools'])}" if d.get("tools") else "")
    if k == "shell_commands":
        what = {"failed": "Shell commands that failed", "succeeded": "Shell commands that succeeded"}.get(
            d.get("outcome"), "Shell commands")
        return what + (f" containing {shown}" if ph else "")
    if k == "files_edited":
        return "Files edited" + (f" matching {', '.join(d['files'])}" if d.get("files") else "")
    if k == "minutes":
        return "Minutes from the skill loading to the end of the session"
    if k == "corrections":
        return f"Corrections of the kind {d['only']}" if d.get("only") else "Corrections, all kinds"
    return "Computed by the pack's own code"


# ---------- computing, on the member's computer ----------

def _matcher(phrases):
    # Every phrase is matched as plain words, whatever the server sent: a member's computer never runs a pattern.
    rxs = [re.compile(r"(?<!\w)" + re.escape(p) + r"(?!\w)", re.I) for p in phrases[:MAX_PHRASES]
           if isinstance(p, str)]
    return lambda text: any(rx.search(text or "") for rx in rxs) if rxs else True


def compute(defs, events, since, corrections=None):
    """events: the session log, as dicts with "ts", "kind" and the record fields (prompt text, turn_end
    text, tool name, shell command and exit_code, edited path). corrections: {kind id: count} sorted on
    this computer, or None. -> {name: number} for every metric this module can compute (not "pack")."""
    after = [e for e in events if e.get("ts", 0) >= since]
    out = {}
    for d in defs:
        k = d["kind"]
        match = _matcher(d.get("phrases") or [])
        if k == "user_messages":
            out[d["name"]] = sum(1 for e in after if e["kind"] == "prompt" and match(e.get("text")))
        elif k == "assistant_messages":
            out[d["name"]] = sum(1 for e in after if e["kind"] == "turn_end" and match(e.get("text")))
        elif k == "last_user_message":
            prompts = [e for e in after if e["kind"] == "prompt"]
            out[d["name"]] = int(bool(prompts) and match(prompts[-1].get("text")))
        elif k == "tool_calls":
            want = {t.lower() for t in d.get("tools") or []}
            out[d["name"]] = sum(1 for e in after if e["kind"] == "tool"
                                 and (not want or (e.get("name") or "").lower() in want))
        elif k == "shell_commands":
            n = 0
            for e in after:
                if e["kind"] != "shell" or not match(e.get("command")):
                    continue
                code = e.get("exit_code")
                if d.get("outcome") == "failed" and code in (0, None):
                    continue
                if d.get("outcome") == "succeeded" and code != 0:
                    continue
                n += 1
            out[d["name"]] = n
        elif k == "files_edited":
            globs = d.get("files") or []
            paths = {e.get("path") for e in after if e["kind"] == "tool" and e.get("path") and e.get("edit")}
            out[d["name"]] = sum(1 for p in paths if not globs or any(
                fnmatch.fnmatch(p, g) or fnmatch.fnmatch(p.rsplit("/", 1)[-1], g) for g in globs))
        elif k == "minutes":
            last = max((e["ts"] for e in after), default=since)
            out[d["name"]] = round(max(0.0, last - since) / 60.0, 2)
        elif k == "corrections" and corrections is not None:
            out[d["name"]] = corrections.get(d["only"], 0) if d.get("only") else sum(corrections.values())
    return out
