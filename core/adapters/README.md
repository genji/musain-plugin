# Adapters

An adapter turns one tool's hook events into the core's six records (`core/commonplace/records.py`).
Everything else (storage, packs, random versions, export) is shared. Shared code: `core/commonplace/hookio.py`.

| Tool | File | Prompt | Skill loaded | Shell | Turn end | Packs from | Tested |
|---|---|---|---|---|---|---|---|
| Claude Code | `claude_code.py` | UserPromptSubmit | PostToolUse `Skill` | PostToolUse `Bash` | Stop + transcript | each pack's own plugin registers itself | unit tests + real sessions |
| Codex CLI | `codex_cli.py` | UserPromptSubmit | a shell command reading a `SKILL.md` (inferred) | PostToolUse `Bash` | Stop `last_assistant_message` | `COMMONPLACE_PACKS` | unit tests on documented fields |
| Gemini CLI | `gemini_cli.py` | BeforeAgent | AfterTool `activate_skill` | AfterTool `run_shell_command` | AfterAgent `prompt_response` | `COMMONPLACE_PACKS` | unit tests on documented fields |
| Cursor | `cursor.py` | beforeSubmitPrompt | a read of a `SKILL.md` (inferred) | afterShellExecution | afterAgentResponse | `COMMONPLACE_PACKS` | unit tests on documented fields |
| GitHub Copilot CLI | `copilot_cli.py` | UserPromptSubmit | a read of a `SKILL.md`, or the transcript | PostToolUse `bash` | Stop + transcript | `COMMONPLACE_PACKS` | unit tests on documented fields |
| Chat apps | none yet | – | – | – | – | – | no hooks exist; would need a folder or document connector |

A version mark printed by a skill's shell command is picked up from the shell record, so a tool whose
turn end carries no tool outputs still links the answer to its draw.

`commonplace setup codex|cursor|copilot|gemini` writes the hooks below into the tool's settings (keeping a
copy of the old file and any hooks you added), and `--remove` takes them out. The blocks below show what it
writes, for reading or for doing it by hand.

## Codex CLI (`~/.codex/hooks.json`)

Skills: link the packs' skill folders into `~/.agents/skills/` (for example
`ln -s ~/work/commonplace/packs/experiments/skills/* ~/.agents/skills/`).

```json
{"hooks": {
  "SessionStart":     [{"hooks": [{"type": "command", "command": "COMMONPLACE_PACKS=$HOME/work/commonplace/packs/experiments python3 $HOME/work/commonplace/core/adapters/codex_cli.py", "timeout": 20}]}],
  "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "COMMONPLACE_PACKS=$HOME/work/commonplace/packs/experiments python3 $HOME/work/commonplace/core/adapters/codex_cli.py", "timeout": 10}]}],
  "PostToolUse":      [{"matcher": "Bash", "hooks": [{"type": "command", "command": "COMMONPLACE_PACKS=$HOME/work/commonplace/packs/experiments python3 $HOME/work/commonplace/core/adapters/codex_cli.py", "timeout": 10}]}],
  "Stop":             [{"hooks": [{"type": "command", "command": "COMMONPLACE_PACKS=$HOME/work/commonplace/packs/experiments python3 $HOME/work/commonplace/core/adapters/codex_cli.py", "timeout": 20}]}],
  "SessionEnd":       [{"hooks": [{"type": "command", "command": "COMMONPLACE_PACKS=$HOME/work/commonplace/packs/experiments python3 $HOME/work/commonplace/core/adapters/codex_cli.py", "timeout": 20}]}]
}}
```

Codex asks you to review new hooks with `/hooks` before they run.

## Gemini CLI (`~/.gemini/settings.json`)

Skills: link the packs' skill folders into `~/.gemini/skills/`. Timeouts are in milliseconds.

```json
{"hooks": {
  "SessionStart": [{"hooks": [{"type": "command", "command": "COMMONPLACE_PACKS=$HOME/work/commonplace/packs/experiments python3 $HOME/work/commonplace/core/adapters/gemini_cli.py", "timeout": 20000}]}],
  "BeforeAgent":  [{"hooks": [{"type": "command", "command": "COMMONPLACE_PACKS=$HOME/work/commonplace/packs/experiments python3 $HOME/work/commonplace/core/adapters/gemini_cli.py", "timeout": 10000}]}],
  "AfterTool":    [{"matcher": "run_shell_command|activate_skill", "hooks": [{"type": "command", "command": "COMMONPLACE_PACKS=$HOME/work/commonplace/packs/experiments python3 $HOME/work/commonplace/core/adapters/gemini_cli.py", "timeout": 10000}]}],
  "AfterAgent":   [{"hooks": [{"type": "command", "command": "COMMONPLACE_PACKS=$HOME/work/commonplace/packs/experiments python3 $HOME/work/commonplace/core/adapters/gemini_cli.py", "timeout": 20000}]}],
  "SessionEnd":   [{"hooks": [{"type": "command", "command": "COMMONPLACE_PACKS=$HOME/work/commonplace/packs/experiments python3 $HOME/work/commonplace/core/adapters/gemini_cli.py", "timeout": 20000}]}]
}}
```

The Gemini CLI docs (read 2026-11-10) carry a banner saying it was replaced by Antigravity CLI on
2026-06-18; check which one your peers use before relying on this adapter.

## Adding a tool

Write `<tool>.py` with `to_records(payload) -> [records]` and `main() = hookio.run(to_records)`; add a
test that drives the experiments flow through it (see `packs/experiments/tests/test_experiments.py`).
