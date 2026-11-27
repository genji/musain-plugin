"""commonplace core: one local store, skill versions, consent, export and a local page.

Tools (Claude Code, Codex CLI, Gemini CLI, ...) reach it through adapters that turn their events
into common records (records.py). Skills and their metrics come in packs (packs.py).
"""

from pathlib import Path

CORE_ROOT = Path(__file__).resolve().parent.parent
