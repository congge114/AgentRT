# agentrt

Lightweight, CLI-first **Durable Agent Runtime** built in Python + SQLite (WAL).

## v0.1 Capabilities

- **DAG / State Machine Execution**: Multi-step declarative YAML graphs with safe AST conditional branching (`==`, `!=`, `in`, `and`/`or`) and retries.
- **Rule-Based Model Router**: Unified OpenAI-compatible HTTP client (`/v1/chat/completions`) routing simple tasks to local models (Ollama/vLLM) and complex tasks to cloud models, with automatic local → cloud escalation on schema/retry failure.
- **Process-Level Tool Sandbox**: Workspace `realpath` containment (blocks traversal & symlink escape), command & env allowlists, process-group (`PGID`) timeout kill (terminates child + grandchild processes), structured JSON Schema validation, and pre-write file snapshots.
- **Durable SQLite Checkpointing**: 3-table WAL schema (`runs`, `step_attempts`, `approvals`) with single-transaction step commits and PID ownership locks. Survives `SIGKILL` (`kill -9`) and resumes via `run_id` without re-running completed steps.
- **Human-in-the-Loop & Crash-Safe Saga Rollback**: High-risk nodes persist a pending approval and exit cleanly (`exit code 2`) until confirmed via CLI; failures automatically run reverse-order compensations (restoring file snapshots and custom rollback actions), even surviving crashes mid-rollback.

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
```

## Run Tests (Including Real `SIGKILL` Crash-Recovery Proof)

```bash
pytest -v
```
