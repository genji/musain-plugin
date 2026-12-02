"""Kinds of shared item. Shared by the server (what an upload may hold) and the plugin (how to install it).

A shared item is a skill, a standard, a set of examples, a check... Each version of an item is a small set of
text files: a main file, which the assistant reads first, plus optional files beside it (scripts, references,
examples). Every kind is installed as a folder in the tools' skills folders, because that is the one place all
the supported tools (Claude Code, Codex, Cursor, Copilot, Gemini CLI) look for knowledge to load; the main file
is the folder's SKILL.md. Testing versions, serving them, the evidence, communities and collections never look
inside the files, so they work the same for every kind.

To add a kind: add an entry to KINDS. To deliver a kind somewhere else than a skills folder (a hook, a tool's
settings, a model's weights), give it its own installer in core/musain/commons.py (see INSTALLERS there).
"""

import posixpath
import re

# key -> label (singular), plural, what it is, the folders its extra files may go in, the hint for the main text
KINDS = {
    "skill": {"label": "Skill", "plural": "Skills", "about": "Instructions the assistant follows for one kind of work.",
              "folders": ("scripts", "references", "reference", "assets", "examples"),
              "main": "Instructions, written for the assistant."},
    "standard": {"label": "Standard", "plural": "Standards",
                 "about": "A rule the work must meet, such as how results are reported or a house style.",
                 "folders": ("references", "examples"),
                 "main": "The standard, written for the assistant: what the work must meet and how to check it."},
    "examples": {"label": "Examples", "plural": "Examples",
                 "about": "Good work to copy and failures to avoid, each with why.",
                 "folders": ("examples", "references"),
                 "main": "When to use these examples and what to take from them. Put the examples in files."},
    "check": {"label": "Check", "plural": "Checks",
              "about": "A script that checks an output, such as whether every number in a report exists in the data.",
              "folders": ("scripts", "references", "tests"),
              "main": "When to run the check, the command, and what to do with its result."},
    "workflow": {"label": "Workflow", "plural": "Workflows",
                 "about": "Steps the assistant follows across several tasks, stopping to ask you where only you "
                          "can decide.",
                 "folders": ("references", "examples"),
                 "main": "The steps, written for the assistant: which task each step uses, what it hands to the next "
                         "step, and where to stop and ask the person."},
}
DEFAULT = "skill"
MAIN = "SKILL.md"
MAX_FILES = 60
MAX_FILE = 100_000          # characters per file
MAX_TOTAL = 600_000         # characters per version, main text included
# One to five names, the last with an extension. A name may start with _ (__init__.py, _shared) but never with a
# dot, so nothing hidden and nothing outside the item's folder (".." is refused on its own as well).
PATH_RX = re.compile(r"[a-z0-9_][a-z0-9_.-]{0,59}(/[a-z0-9_][a-z0-9_.-]{0,59}){0,4}\.[a-z0-9]{1,8}", re.I)
CODE = {".py", ".sh", ".bash", ".zsh", ".js", ".mjs", ".ts", ".rb", ".pl", ".r", ".jl", ".lua", ".ps1"}


def kind(key):
    return KINDS.get(key or DEFAULT) or KINDS[DEFAULT]


def is_code(path):
    return posixpath.splitext(path)[1].lower() in CODE


def check_files(key, files):
    """-> list of problems with the extra files of a version (empty when they are fine).

    files: {relative path: text}. A path is one to five plain names, the last with an extension, under one of
    the kind's folders; text only. These rules keep every file inside the item's own folder when installed."""
    if key not in KINDS:
        return [f"unknown kind {str(key)[:40]!r}"]
    if files is None:
        return []
    if not isinstance(files, dict):
        return ["files are a list of names and texts"]
    out = []
    if len(files) > MAX_FILES:
        out.append(f"at most {MAX_FILES} files")
    total = 0
    for path, text in files.items():
        shown = repr(path)[:60]
        if not isinstance(path, str) or not PATH_RX.fullmatch(path) or ".." in path:
            out.append(f"{shown} is not a plain file name such as scripts/check.py")
            continue
        if path.split("/")[0] not in KINDS[key]["folders"]:
            out.append(f"{shown} must be in one of: {', '.join(KINDS[key]['folders'])}")
        if not isinstance(text, str):
            out.append(f"{shown} is not text")
            continue
        if len(text) > MAX_FILE:
            out.append(f"{shown} is longer than {MAX_FILE:,} characters")
        if "\0" in text:
            out.append(f"{shown} is not text")
        total += len(text)
    if total > MAX_TOTAL:
        out.append(f"the files hold more than {MAX_TOTAL:,} characters")
    return out
