# AgentRT

Lightweight, CLI-first & macOS Desktop **Durable Multi-Agent Runtime** built in Python + SQLite (WAL).

> Run multi-agent workflows across your local coding harnesses (`Antigravity / agy`, `Codex`, `Claude Code`, `Gemini CLI`, `OpenCode`, `Aider`, `Cursor`, `Goose`) and OpenAI-compatible models (Ollama & cloud) with atomic SQLite checkpoints, real `SIGKILL` crash recovery, Human-in-the-Loop approvals, and reverse Saga rollback.

## Highlights (v1.2.0)

- **Parallel Git Worktree Isolation (`isolate_worktrees`)**: Automatically isolates concurrent `auto_team` and `parallel` workers in detached `git worktree` sandboxes so multiple coding agents never collide on the same files — and discarded/rolled-back runs leave your main repo 100% clean.
- **Built-In Diff Review & 1-Click Merge/Discard (`文件改动`)**: Inspect colorized per-worker unified diffs right inside the desktop app with safe conflict checking, then apply cleanly into your repo or discard the worktree in one click.
- **Editable Plan Approval (HITL State Editing)**: When `require_plan_approval: true` pauses an `auto_team` run after decomposition, edit subtask titles, prompts, assigned agents/models, or add/remove subtasks directly in the approval modal before dispatching workers.
- **Multi-Turn Follow-Up Chaining (`继续追问 / 接着改`)**: Continue directly from any completed/stopped run with a single follow-up prompt that inherits workspace, settings, and a concise prior summary.
- **Auto Verification Self-Repair Loop & Budget Guardrails**: Configure an optional `verify_command` (e.g. `pytest -q`, `npm test`) so failed checks automatically feed error output back to the responsible worker for targeted repair, plus `budget.max_total_tokens` / `budget.max_steps` cutoffs to prevent runaway loops.
- **Auto Multi-Agent Team (`type: auto_team`)**: Give a single plain-language goal — a Planner decomposes it into parallel subtasks, dispatches them concurrently across your selected local agents/models, and synthesizes the final report. Supports optional Plan Approval and **selective retry of failed workers** without re-running succeeded branches.
- **3-Pane Native macOS Workbench (`AgentRT.app`)**:
  - **Inline Command Composer** directly on the home canvas (zero modal wall, native macOS folder picker, saved team presets, 1-click platform/agent/model selection).
  - **Frameless Reading Canvas** with safe zero-dependency Markdown rendering, interactive dot-grid DAG visualization, and execution timeline.
  - **Live Inspector Rail (`⌘I`)** pairing a real-time vertical execution pipeline tree with live streaming `stdout/stderr` logs.
- **Local Harness Discovery & Direct Selection (`type: harness`)**: Auto-discovers installed local CLI harnesses, agents, skills, and live model lists (`agy models`, `~/.codex/models_cache.json`, Ollama `/api/tags`), plus custom `.md` agent import — never reading `auth.json` or credential files.
- **Hardened Process Sandbox**: Workspace `realpath` containment (blocks traversal & symlinks), command & env allowlists, PGID timeout & live user cancellation kill (including grandchild processes), streaming output truncation + spill logs, secret redaction before SQLite persistence, optional macOS `sandbox-exec` Seatbelt isolation, and durable pre-write file snapshots.
- **SQLite WAL Durability, Time-Travel Fork & Crash-Safe Rollback**: Every step, branch, and approval commits atomically; survives `kill -9` (`SIGKILL`) and resumes seamlessly via `run_id`; supports checkpoint branching (`agentrt fork`) and crash-safe reverse Saga compensation.

## Quick Start

```bash
pip install -e ".[dev]"

# Launch the 3-pane Desktop Workbench
agentrt ui

# Run a YAML workflow from the terminal
agentrt run examples/demo_workflow.yaml --context '{"task": "write hello.txt"}'

# Inspect run status, attempts, and pending approvals
agentrt status <run_id>

# Approve a suspended high-risk step and resume
agentrt approve <run_id> --resume

# Resume after Ctrl+C / SIGKILL / crash
agentrt resume <run_id>

# Fork from any step with an overridden prompt/model
agentrt fork <run_id> --from <node_id> --resume

# Discover installed local harnesses and agents
agentrt harnesses --json
```

## Build Standalone macOS App (`AgentRT.app` & `.dmg`)

```bash
python3 packaging/build_app.py
open dist/AgentRT.app

# Standalone CLI mode via the bundled app binary
dist/AgentRT.app/Contents/MacOS/AgentRT --cli --help
```

## Run Tests (Crash Recovery, HITL, Parallel, Adversarial Torture)

```bash
pytest -v
```

## License

[MIT](LICENSE)
