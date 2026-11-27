---
description: Send my counts to the pilot website, after showing me exactly what would be sent
allowed-tools: Bash(python3:*)
---

1. Run `python3 "${CLAUDE_PLUGIN_ROOT}/cp.py" upload < /dev/null` and show the user the preview it prints, as it is. Without approval it sends nothing.
2. Ask the user whether to send it. Only if they say yes in their own reply, run `python3 "${CLAUDE_PLUGIN_ROOT}/cp.py" upload --yes` and report the result.

If the address is missing, tell the user to set `COMMONPLACE_URL` to the pilot website's address.
