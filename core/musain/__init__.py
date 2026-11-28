"""musain core: one local store, skill versions, consent, export and a local page.

Tools (Claude Code, Codex CLI, Gemini CLI, ...) reach it through adapters that turn their events
into common records (records.py). Skills and their metrics come in packs (packs.py).
"""

import os
from pathlib import Path

# The project was called commonplace: settings named COMMONPLACE_* still work, under their new names.
for _key, _value in list(os.environ.items()):
    if _key.startswith("COMMONPLACE_") and "MUSAIN_" + _key[12:] not in os.environ:
        os.environ["MUSAIN_" + _key[12:]] = _value

CORE_ROOT = Path(__file__).resolve().parent.parent
