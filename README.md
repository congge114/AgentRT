# AgentRT v1.0.0

Lightweight, CLI-first & macOS Desktop **Durable Multi-Agent Runtime** built in Python + SQLite (WAL).

## v1.0.0 Capabilities

- **Auto Multi-Agent Team (`type: auto_team`)**: Give a single natural-language goal — a Planner agent decomposes it into parallel subtasks, dispatches them concurrently across your local `Antigravity (agy)`, `Codex`, `Claude`, or Ollama/cloud agents, and synthesizes the final deliverable with per-phase SQLite checkpoints and optional Plan Approval.
- **Local Harness Discovery & Direct Selection (`type: harness`)**: Automatically discovers local `codex` (including system agents & models), `antigravity (agy)` (including live `agy models`, custom & plugin agents, and skills), `claude`, `gemini`, `opencode`, `aider`, `cursor`, and `goose`, plus custom `.md` agent import via macOS Finder.
- **DAG / State Machine & Parallel Fan-Out / Fan-In**: Declarative YAML graphs with safe AST conditional branching, retries, durable ReAct tool-calling loops (`type: agent`), and crash-safe `type: parallel` branches.
- **Rule-Based Model Router & Ollama Discovery**: Unified OpenAI-compatible HTTP/SSE client with local→cloud auto-escalation, global `~/.agentrt/providers.yaml`, and per-step latency & token metrics.
- **Hardened Process Sandbox**: Workspace `realpath` containment, command & env allowlists, PGID timeout kill (including grandchild processes), output truncation + spill logs, secret redaction before SQLite persistence, optional macOS `sandbox-exec` Seatbelt isolation, and pre-write file snapshots.
- **Durable SQLite Checkpointing, Fork & Saga Rollback**: Survives `SIGKILL` (`kill -9`) and resumes seamlessly via `run_id`; supports checkpoint time-travel (`agentrt fork`), HITL approval gates (with native macOS notifications), and crash-safe reverse Saga rollback.
- **Standalone macOS App (`AgentRT.app` & `AgentRT-1.0.0-arm64.dmg`)**: Zero-YAML Simple Mode (Auto Multi-Agent & Single Agent), realtime SSE updates, live SVG DAG visualization, and bundled zero-dependency CLI.

## Quick Start

```bash
pip install -e ".[dev]"

# Run a workflow
agentrt run examples/demo_workflow.yaml --context '{"task": "write hello.txt"}'

# Inspect status / attempts / approvals
agentrt status <run_id>

# Approve a suspended high-risk action and resume
agentrt approve <run_id> --resume

# Resume after Ctrl+C / SIGKILL / crash
agentrt resume <run_id>

# Launch native Desktop Console
agentrt ui
```

## Build macOS Desktop App (`AgentRT.app`)

```bash
python3 packaging/build_app.py
open dist/AgentRT.app

# Standalone CLI mode using the bundled binary
dist/AgentRT.app/Contents/MacOS/AgentRT --cli --help
```

## Run Tests (Including Real `SIGKILL` Crash-Recovery Proof)

```bash
pytest -v
```
