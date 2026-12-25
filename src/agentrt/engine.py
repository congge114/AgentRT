"""Durable DAG execution engine with checkpoint resume, HITL, and Saga rollback."""

from __future__ import annotations

import copy
import hashlib
import json
import re
import shlex
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .harnesses import build_harness_command, discover_harnesses, load_agent_body, resolve_harness_agent
from .providers import merge_default_models
from .router import RouteDecision, call_openai_compatible, select_route
from .sandbox import RunCancelledError, ToolSandbox, _check_cancelled, redact_secrets, restore_fs_snapshot
from .schema import (
    NodeSpec,
    WorkflowSpec,
    eval_condition,
    render_value,
    validate_output_schema,
)
from .store import AttemptStart, RunLockedError, SQLiteStore, StepCompletion
from .worktree import ensure_worker_worktree, find_git_root, remove_worktree, worker_path

MAX_CRASH_RECOVERIES_PER_NODE = 5
_VERIFY_RUNNERS = ["pytest", "python3", "python", "npm", "pnpm", "yarn", "node", "go", "cargo", "make"]


class BudgetExceededError(RuntimeError):
    pass


class _VerificationError(RuntimeError):
    pass


def _parse_verify_cmd(cmd: list[str] | str) -> list[str]:
    args = shlex.split(cmd) if isinstance(cmd, str) else list(cmd)
    if not args or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.+-]*", args[0]) or ".." in args[0]:
        raise ValueError("Expected a non-empty verification command with a plain executable name")
    return args


def _repair_prompt(prompt: str, error: str) -> str:
    return f"{prompt}\n\nPrevious verification command failed:\n{error[-4000:]}\nFix the issue and re-verify."


def _render_prompt(node: NodeSpec, env: dict[str, Any]) -> str:
    # A previous answer may itself contain template syntax. Keep the handoff literal.
    if env["context"].get("_parent_run_id") and (node.prompt or "").startswith("[Previous Goal]"):
        return str(node.prompt)
    return str(render_value(node.prompt, env))



def _extract_json_object(text: str) -> dict[str, Any]:
    decoder = json.JSONDecoder()
    try:
        value = decoder.decode(text)
    except json.JSONDecodeError:
        # Prefer an explicitly fenced answer over incidental braces in CLI logs.
        fenced = re.findall(r"```(?:json)?\s*(.*?)```", text, re.I | re.S)
        for candidate in [*fenced, text]:
            for start in re.finditer(r"\{", candidate):
                try:
                    value, _ = decoder.raw_decode(candidate, start.start())
                except json.JSONDecodeError:
                    continue
                return value
    else:
        if isinstance(value, dict):
            return value
    raise ValueError("Expected a JSON object")


def _team_roster(node: NodeSpec, workflow: WorkflowSpec) -> list[dict[str, Any]]:
    project = Path(workflow.sandbox.workspace_root).resolve()
    if not node.team_workers:
        discovered = discover_harnesses(project_dir=project)
        entries = discovered.get("harnesses", discovered)
        if isinstance(entries, dict):
            installed = [
                {"harness": name} for name, info in entries.items()
                if isinstance(info, dict) and info.get("installed")
            ]
        else:
            installed = [{"harness": info["id"]} for info in entries if info["installed"]]
        return installed or [{"harness": f"llm_{tier}", "tier": tier} for tier in workflow.models]

    roster = []
    for member in node.team_workers:
        harness = member.get("harness")
        if harness not in (None, "", "llm_local", "llm_cloud"):
            try:
                resolve_harness_agent(harness, member.get("agent"), project_dir=project)
            except (ValueError, RuntimeError, OSError, KeyError):
                continue
        roster.append(member)
    return roster


def _normalize_team_plan(
    raw: Any, roster: list[dict[str, Any]], limit: int,
) -> dict[str, Any]:
    plan = raw if isinstance(raw, dict) else _extract_json_object(str(raw))
    tasks = plan.get("subtasks")
    if not isinstance(tasks, list) or not tasks:
        raise ValueError("Team plan requires non-empty subtasks")
    normalized = []
    for index, task in enumerate(tasks[:limit], 1):
        if not isinstance(task, dict) or not isinstance(task.get("prompt"), str) or not task["prompt"].strip():
            raise ValueError(f"Subtask {index} requires a prompt")
        # Only allow assignments from the roster shown to the planner.
        member = next((
            worker for worker in roster
            if worker.get("harness") == task.get("harness")
            and all(not task.get(k) or task[k] == worker.get(k) for k in ("agent", "model", "tier"))
        ), roster[0])
        normalized.append({
            "id": f"sub_{index}",
            "title": str(task.get("title") or f"Subtask {index}"),
            "prompt": task["prompt"].strip(),
            **{key: member.get(key) for key in ("harness", "agent", "model", "tier")},
        })
    return {"strategy": str(plan.get("strategy") or ""), "subtasks": normalized}


@dataclass(frozen=True)
class _PreparedAttempt:
    input_data: Any
    route: RouteDecision | None = None
    model_tier: str | None = None
    model_name: str | None = None


class ApprovalRejectedError(RuntimeError):
    """Raised when a human rejects a gated node."""


@dataclass
class RunResult:
    run_id: str
    status: str
    current_node_id: str | None
    context: dict[str, Any]
    error: str | None = None
    pending_approval: dict[str, Any] | None = None


class DurableEngine:
    """Executes workflows step-by-step with atomic SQLite checkpoints."""

    _active_lock = threading.Lock()
    _budget_lock = threading.Lock()
    _approval_lock = threading.Lock()
    _active_runs: dict[tuple[Path, str], threading.Event] = {}

    @classmethod
    def active_run_ids(cls, db_path: Path | None = None) -> list[str]:
        with cls._active_lock:
            return [rid for db, rid in cls._active_runs if db_path is None or db == db_path]

    def __init__(
        self, store: SQLiteStore, snapshot_dir: str | Path | None = None,
        on_log: Callable[[str, str, str], None] | None = None,
    ) -> None:
        self.on_log = on_log
        self.store = store
        self._db = store.db_path.resolve()
        self.snapshot_dir = (
            Path(snapshot_dir)
            if snapshot_dir is not None
            else self.store.db_path.parent / ".agentrt_snapshots"
        )

    def start(
        self,
        workflow: WorkflowSpec,
        *,
        run_id: str | None = None,
        initial_context: dict[str, Any] | None = None,
    ) -> RunResult:
        rid = run_id or f"run_{uuid.uuid4().hex[:12]}"
        workflow = merge_default_models(workflow)
        ctx = copy.deepcopy(initial_context or {})
        ctx.setdefault("steps", {})
        self.store.create_run(
            rid,
            workflow.model_dump(mode="json"),
            initial_context=ctx,
        )
        return self.resume(rid)

    def fork(
        self,
        source_run_id: str,
        from_node_id: str,
        *,
        new_run_id: str | None = None,
        node_overrides: dict[str, dict[str, Any]] | None = None,
        context_overrides: dict[str, Any] | None = None,
        auto_resume: bool = True,
    ) -> RunResult:
        run = self.store.fork_run(
            source_run_id, from_node_id, new_run_id=new_run_id,
            node_overrides=node_overrides, context_overrides=context_overrides,
        )
        return self.resume(run["id"]) if auto_resume else self._build_result(run["id"])

    def _check_budget(self, run_id: str, workflow: WorkflowSpec) -> None:
        budget = workflow.budget
        if budget is None:
            return
        usage = self.store.get_run_usage(run_id)
        for field, used in (("max_total_tokens", usage["total_tokens"]), ("max_steps", usage["executed_steps"])):
            limit = getattr(budget, field)
            if limit is not None and used >= limit:
                raise BudgetExceededError(f"BudgetExceededError: {field}={limit} reached (used {used})")

    def _start_execute(self, workflow: WorkflowSpec, attempt: AttemptStart) -> int:
        if workflow.budget is None:
            return self.store.start_attempt(attempt)
        # Reserve the step before a parallel sibling can check the same allowance.
        with self._budget_lock:
            self._check_budget(attempt.run_id, workflow)
            return self.store.start_attempt(attempt)

    def approve_with_edits(
        self, run_id: str, *, comment: str | None = None, edited_plan: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._approval_lock:
            if edited_plan is not None:
                pending = self.store.get_pending_approval(run_id)
                if not pending:
                    raise KeyError(f"No pending approval found for run '{run_id}'")
                plan_id = pending["node_id"]
                if not plan_id.endswith("::plan"):
                    raise ValueError("Only a pending team plan can be edited")
                run = self.store.get_run(run_id)
                workflow = WorkflowSpec.model_validate(run["workflow_snapshot"])
                node = workflow.nodes[plan_id.removesuffix("::plan")]
                tasks = edited_plan.get("subtasks")
                strategy = edited_plan.get("strategy", "")
                if not isinstance(strategy, str) or not isinstance(tasks, list) or not 1 <= len(tasks) <= node.max_subtasks:
                    raise ValueError(f"Expected a strategy string and 1 to {node.max_subtasks} subtasks")
                roster = _team_roster(node, workflow)
                for member in roster:
                    if member.get("harness") in ("llm_local", "llm_cloud"):
                        member.setdefault("tier", member["harness"].removeprefix("llm_"))
                normalized = []
                ids = set()
                for index, task in enumerate(tasks, 1):
                    if not isinstance(task, dict):
                        raise ValueError(f"Invalid subtask {index}")
                    for key in ("id", "title", "prompt", "harness", "tier", "agent", "model"):
                        if task.get(key) is not None and not isinstance(task[key], str):
                            raise ValueError(f"Invalid subtask {key}")
                    sub_id = (task.get("id") or f"sub_{index}").strip()
                    prompt = (task.get("prompt") or "").strip()
                    if not prompt or not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", sub_id) or sub_id in ids:
                        raise ValueError("Each subtask needs a unique safe id and a non-empty prompt")
                    ids.add(sub_id)
                    member = next((m for m in roster if all(
                        not task.get(k) or task[k] == m.get(k) for k in ("harness", "tier", "agent", "model")
                    )), None)
                    if member is None:
                        raise ValueError(f"Unknown worker assignment for {sub_id}")
                    normalized.append({
                        "id": sub_id, "title": (task.get("title") or "").strip() or f"Subtask {index}",
                        "prompt": prompt, **{k: member.get(k) for k in ("harness", "tier", "agent", "model")},
                    })
                plan = {"strategy": strategy.strip(), "subtasks": normalized}
                if not self.store.update_latest_succeeded_attempt_output(run_id, plan_id, plan):
                    raise ValueError("Missing completed team plan")
            return self.store.decide_pending_approval(run_id, "approved", comment=comment)

    def create_followup_run(
        self, source_run_id: str, prompt: str, *, mode: str = "same", workspace_root: str | None = None,
    ) -> str:
        summary = self.store.get_run_summary(source_run_id)
        if not summary:
            raise KeyError(f"Run '{source_run_id}' not found")
        if mode not in ("same", "auto_team", "single") or not prompt.strip():
            raise ValueError("Invalid follow-up mode or empty prompt")
        source = summary["run"]
        workflow = WorkflowSpec.model_validate(source["workflow_snapshot"])
        steps = source["context"].get("steps", {})
        last = next((a["node_id"] for a in reversed(summary["attempts"])
                     if a["kind"] == "execute" and a["status"] == "succeeded" and a["node_id"] in steps), None)
        result = steps.get(last, source.get("error") or source["status"])
        if isinstance(result, dict):
            for key in ("final_summary", "summary", "answer", "stdout", "text", "content"):
                if result.get(key):
                    result = result[key]
                    break
        if not isinstance(result, str):
            result = json.dumps(result, ensure_ascii=False)
        node = workflow.nodes[workflow.entry]
        if not node.prompt:
            node = next((n for n in workflow.nodes.values() if n.prompt), node)
        goal = (_render_prompt(node, self._eval_env(source["context"])) if node.prompt else workflow.name)
        goal = goal.rsplit("[Follow-Up Request]", 1)[-1].strip()
        handoff = (f"[Previous Goal]\n{goal}\n\n[Previous Result Summary]\n{result[:6000]}"
                   f"\n\n[Follow-Up Request]\n{prompt.strip()}")
        config = node.model_dump()
        config.update(prompt=handoff, edges=[], branches=[], set_context={})
        if mode == "auto_team" and node.type != "auto_team":
            config.update(type="auto_team", planner_harness=node.harness, planner_model=node.model)
            if node.harness and not node.team_workers:
                config["team_workers"] = [{"harness": node.harness, "model": node.model, "agent": node.agent}]
        elif mode == "single" and node.type == "auto_team":
            harness = node.planner_harness or node.harness
            config.update(type="llm", model=node.planner_model or node.model)
            if harness in ("llm_local", "llm_cloud"):
                config.update(tier=harness.removeprefix("llm_"))
            elif harness:
                config.update(type="harness", harness=harness)
        elif not node.prompt:
            config.update(type="llm")
        if workspace_root is not None:
            workflow.sandbox.workspace_root = workspace_root
        workflow.nodes = {workflow.entry: NodeSpec.model_validate(config)}
        new_id = f"run_{uuid.uuid4().hex[:12]}"
        self.store.create_run(new_id, workflow.model_dump(mode="json"),
                              initial_context={"steps": {}, "_parent_run_id": source_run_id})
        return new_id

    def _worktree_dir(self, run_id: str) -> Path:
        base = self.snapshot_dir.resolve()
        directory = base / run_id / "worktrees"
        if not run_id or Path(run_id).name != run_id or run_id in (".", "..") or directory.resolve() != directory:
            raise ValueError("Unsafe worktree directory")
        return directory

    def worktree_paths(self, run_id: str, worker_id: str, info: dict[str, Any]) -> tuple[Path, Path]:
        path = worker_path(self._worktree_dir(run_id), worker_id)
        if str(path) != info["worktree_path"] or info["worker_id"] != worker_id:
            raise ValueError("Worktree does not belong to this run")
        return Path(info["repo_root"]), path

    def discard_ready_worktrees(self, run_id: str) -> list[str]:
        run = self.store.get_run(run_id)
        trees = run["context"].get("_worktrees", {}) if run else {}
        errors = []
        for worker_id, info in trees.items():
            if info.get("status") != "ready":
                continue
            try:
                if not remove_worktree(*self.worktree_paths(run_id, worker_id, info)):
                    raise RuntimeError("Could not remove worktree")
                info["status"] = "discarded"
                self.store.update_run_context(run_id, {"_worktrees": trees})
            except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                errors.append(f"{worker_id}: {exc}")
        return errors

    def _worker_sandboxes(
        self, run_id: str, node: NodeSpec, workflow: WorkflowSpec, sandbox: ToolSandbox,
        context: dict[str, Any], workers: list[str],
    ) -> dict[str, ToolSandbox]:
        root = find_git_root(sandbox.workspace_root) if node.isolate_worktrees and workers else None
        if not root:
            return dict.fromkeys(workers, sandbox)
        trees = context.setdefault("_worktrees", {})
        sandboxes = {}
        for sub_id in workers:
            wt = ensure_worker_worktree(root, self._worktree_dir(run_id), sub_id)
            previous = trees.get(sub_id, {})
            base = previous["base_commit"] if previous.get("status") == "ready" else wt.base_commit
            trees[sub_id] = {"worker_id": sub_id, "repo_root": str(root), "worktree_path": str(wt.worktree_path),
                             "base_commit": base, "status": "ready"}
            self.store.update_run_context(run_id, {"_worktrees": trees})
            spec = workflow.sandbox.model_copy(update={"workspace_root": str(wt.worktree_path)})
            sandboxes[sub_id] = ToolSandbox(spec, self.snapshot_dir / run_id)
        return sandboxes

    def _verify(
        self, run_id: str, node_id: str, node: NodeSpec, workflow: WorkflowSpec,
        sandbox: ToolSandbox, cycle: int,
    ) -> None:
        if node.verify_command is None:
            return
        cmd = _parse_verify_cmd(node.verify_command)
        allowed = [*workflow.sandbox.allowed_commands, *_VERIFY_RUNNERS]
        if cmd[0] not in allowed:
            raise ValueError(f"Verification command is not allowed: {cmd[0]}")
        spec = workflow.sandbox.model_copy(update={
            "workspace_root": str(sandbox.workspace_root), "allowed_commands": allowed,
        })
        verifier = ToolSandbox(spec, self.snapshot_dir / run_id)

        def log(message: str) -> None:
            if self.on_log:
                self.on_log(run_id, node_id, f"[verify {cycle}/{node.verify_max_retries + 1}] {message}\n")

        tail = ""

        def capture(chunk: str) -> None:
            nonlocal tail
            tail = (tail + chunk)[-4000:]

        log(f"Running {cmd[0]}")
        try:
            result = verifier.execute(
                "exec", {"cmd": cmd}, timeout_sec=node.timeout_sec, capture_rollback=False,
                cancel_event=self._active_runs[self._db, run_id], on_output=capture,
            ).output
            if isinstance(result, dict) and result.get("returncode", 0) != 0:
                raise RuntimeError(f"{result.get('stdout', '')}\n{result.get('stderr', '')}".strip()
                                   or f"Exit code {result['returncode']}")
        except RunCancelledError:
            raise
        except Exception as exc:
            tail = redact_secrets(f"{exc}\n{tail}".strip()[-4000:])
            action = "requesting repair" if cycle <= node.verify_max_retries else "retries exhausted"
            log(f"Failed ({action}): {tail}")
            raise _VerificationError(f"Verification failed: {tail}") from exc
        log("Passed")

    def _sandbox_hooks(self, run_id: str, node_id: str, attempt_id: int) -> dict[str, Any]:
        return {
            "on_snapshot": lambda meta: self.store.update_attempt_rollback_meta(attempt_id, meta),
            "cancel_event": self._active_runs[self._db, run_id],
            "on_output": (lambda chunk: self.on_log(run_id, node_id, chunk)) if self.on_log else None,
        }

    def _finish_cancel(self, run_id: str) -> None:
        self.store.stop_run(run_id, owned=True)

    def cancel(self, run_id: str) -> dict[str, Any]:
        with self._active_lock:
            event = self._active_runs.get((self._db, run_id))
            if event is not None:
                event.set()
                return {"run_id": run_id, "status": "cancelling"}
            return {"run_id": run_id, "status": self.store.stop_run(run_id)}

    def validate_worker_retry(self, run_id: str) -> None:
        if run_id in self.active_run_ids(self._db):
            raise RunLockedError(f"Run '{run_id}' is active")
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(f"Run '{run_id}' not found")
        self._check_worker_retry(run)

    def _check_worker_retry(self, run: dict[str, Any]) -> None:
        node_id = run["current_node_id"]
        node = run["workflow_snapshot"]["nodes"].get(node_id, {})
        if run["status"] not in ("failed", "rolled_back", "cancelled", "running") or node.get("type") != "auto_team":
            raise ValueError("Run is not at a resumable auto_team node")
        workers = {
            a["node_id"]: a["status"] for a in self.store.list_attempts(run["id"], kind="execute")
            if a["node_id"].startswith(f"{node_id}::worker::")
        }
        if not any(status in ("failed", "interrupted") for status in workers.values()):
            raise ValueError("No failed or interrupted workers to retry")

    def retry_failed_workers(self, run_id: str) -> RunResult:
        return self.resume(run_id, _retry_workers=True)

    def resume(self, run_id: str, *, _retry_workers: bool = False) -> RunResult:
        with self._active_lock:
            if (self._db, run_id) in self._active_runs:
                raise RunLockedError(f"Run '{run_id}' is already active in this process")
            event = threading.Event()
            self._active_runs[self._db, run_id] = event
        try:
            if _retry_workers:
                current = self.store.get_run(run_id)
                if current is None:
                    raise KeyError(f"Run '{run_id}' not found")
                self._check_worker_retry(current)
            run = self.store.acquire_run(run_id)
            result = self._resume_acquired(run_id, run, _retry_workers)
        except BaseException:
            with self._active_lock:
                self._active_runs.pop((self._db, run_id), None)
            raise
        with self._active_lock:
            self._active_runs.pop((self._db, run_id))
            if event.is_set() and result.status == "waiting_approval":
                self._finish_cancel(run_id)
                return self._build_result(run_id)
        return result

    def _resume_acquired(self, run_id: str, run: dict[str, Any], retry_workers: bool) -> RunResult:
        try:
            if retry_workers:
                self._check_worker_retry(run)
                self.store.set_run_status(run_id, "running", clear_error=True)
                run["status"] = "running"
            workflow = WorkflowSpec.model_validate(run["workflow_snapshot"])
            sandbox = ToolSandbox(workflow.sandbox, self.snapshot_dir / run_id)

            # Terminal states return immediately
            if run["status"] in ("succeeded", "failed", "rolled_back", "cancelled"):
                self.store.release_run(run_id)
                return self._build_result(run_id)

            # Still waiting for human approval
            if run["status"] == "waiting_approval":
                self.store.release_run(run_id)
                return self._build_result(run_id)

            # Crash-safe resume of an in-progress Saga rollback
            if run["status"] == "rolling_back":
                self._run_rollback(run_id, workflow, sandbox)
                return self._build_result(run_id)

            # Normal execution / crash recovery loop
            self.store.set_run_status(run_id, "running")
            return self._execute_loop(run_id, workflow, sandbox)
        except RunCancelledError:
            self._finish_cancel(run_id)
            return self._build_result(run_id)
        except BaseException:
            self.store.release_run(run_id)
            raise

    def _execute_loop(
        self, run_id: str, workflow: WorkflowSpec, sandbox: ToolSandbox
    ) -> RunResult:
        while True:
            _check_cancelled(self._active_runs[self._db, run_id])
            run = self.store.get_run(run_id)
            if run is None:
                raise KeyError(f"Run '{run_id}' not found")
            node_id = run["current_node_id"]
            if node_id is None:
                self.store.release_run(run_id, status="succeeded")
                return self._build_result(run_id)

            node = workflow.nodes[node_id]
            context = run["context"]
            if run["status"] == "waiting_approval":
                return self._build_result(run_id)
            steps_map: dict[str, Any] = context.setdefault("steps", {})

            # If this node already succeeded (e.g., crash edge case), reuse output and advance
            attempts = self.store.list_attempts(run_id, node_id=node_id, kind="execute")
            succeeded = [a for a in attempts if a["status"] == "succeeded"]
            if succeeded:
                last_out = succeeded[-1]["output"]
                steps_map[node_id] = last_out
                next_node = self._select_next_node(node, context, last_out)
                next_status = "running" if next_node is not None else "succeeded"
                self.store.complete_attempt_and_advance(
                    StepCompletion(
                        attempt_id=succeeded[-1]["id"],
                        run_id=run_id,
                        output_data=last_out,
                        rollback_meta=succeeded[-1]["rollback_meta"],
                        new_context=context,
                        next_node_id=next_node,
                        run_status=next_status,
                    )
                )
                if next_node is None:
                    return self._build_result(run_id)
                continue

            # HITL approval gate check
            if node.requires_approval:
                approval = self.store.get_latest_approval(run_id, node_id)
                if approval is None:
                    summary = self._render_approval_summary(node_id, node, context)
                    self.store.request_approval(run_id, node_id, summary)
                    return self._build_result(run_id)
                if approval["status"] == "pending":
                    self.store.release_run(run_id, status="waiting_approval")
                    return self._build_result(run_id)
                if approval["status"] == "rejected":
                    reason = approval.get("comment") or "Rejected by human operator"
                    err_msg = f"Node '{node_id}' rejected at approval gate: {reason}"
                    self._handle_failure(run_id, workflow, sandbox, err_msg)
                    return self._build_result(run_id)

            # Recover any orphaned 'running' attempts left by a prior SIGKILL/crash
            self.store.mark_running_attempts_interrupted(run_id, node_id=node_id, kind="execute")

            # Execute node with retry policy
            execute = {
                "parallel": self._execute_parallel_node,
                "agent": self._execute_agent_node,
                "auto_team": self._execute_auto_team_node,
            }.get(node.type, self._execute_node_with_retries)
            try:
                self._check_budget(run_id, workflow)
                ok, err_msg = execute(run_id, node_id, node, workflow, sandbox, context)
            except BudgetExceededError as exc:
                ok, err_msg = False, str(exc)
            _check_cancelled(self._active_runs[self._db, run_id])
            if not ok:
                self._handle_failure(run_id, workflow, sandbox, err_msg or f"Node '{node_id}' failed")
                return self._build_result(run_id)

    @staticmethod
    def _invoke_team_member(
        spec: dict[str, Any], prompt: str, node: NodeSpec,
        workflow: WorkflowSpec, sandbox: ToolSandbox, **hooks: Any,
    ) -> tuple[Any, str, str, dict[str, Any] | None]:
        harness = spec.get("harness")
        model = spec.get("model")
        if harness not in (None, "", "llm_local", "llm_cloud"):
            name = spec.get("agent")
            info, agent = resolve_harness_agent(
                harness, name, project_dir=Path(workflow.sandbox.workspace_root).resolve(),
            )
            body = None
            if agent:
                model = model or agent.get("model")
                native = harness == "antigravity" and agent.get("scope") not in ("custom", "skill")
                if harness != "claude" and not native:
                    if agent.get("path"):
                        body = load_agent_body(Path(agent["path"]))
                    elif agent.get("prompt_body"):
                        body = str(agent["prompt_body"])[:8000]
            cmd = build_harness_command(
                harness, info["binary_path"], prompt, model=model, agent_name=name,
                agent_body=body, extra_args=node.harness_args,
            )
            result = sandbox.execute_harness(
                cmd, timeout_sec=node.timeout_sec, output_schema=None, parse_json=False, **hooks,
            )
            output = result.output
            if isinstance(output, dict):
                output = output.get("stdout", output.get("text", output))
            if isinstance(output, str):
                output = output.rstrip("\r\n")
            return output, f"harness:{harness}", model or name or info.get("default_model") or harness, None

        tier = spec.get("tier") or (harness.removeprefix("llm_") if harness else node.tier)
        member = node.model_copy(update={"type": "llm", "tier": tier, "model": model})
        route = select_route(member, prompt, workflow, failed_tier=None)
        endpoint = route.endpoint.model_copy(update={"model": model}) if model else route.endpoint
        llm_out = call_openai_compatible(
            endpoint, prompt, system=node.system, expect_json=False, output_schema=None,
        )
        return llm_out["content"], route.tier, llm_out["model"], llm_out.get("usage")

    def _run_team_attempt(
        self, run_id: str, phase_id: str, spec: dict[str, Any], prompt: str,
        node: NodeSpec, workflow: WorkflowSpec, sandbox: ToolSandbox,
        normalize: Callable[[Any], Any] | None = None, *, verify_cycle: int = 0,
    ) -> Any:
        _check_cancelled(self._active_runs[self._db, run_id])
        attempts = self.store.list_attempts(run_id, phase_id, "execute")
        attempt_id = self._start_execute(workflow, AttemptStart(
            run_id, phase_id, "execute", len(attempts) + 1, {**spec, "prompt": prompt},
        ))
        started = time.monotonic()
        usage = None
        try:
            output, tier, model, usage = self._invoke_team_member(
                spec, prompt, node, workflow, sandbox, **self._sandbox_hooks(run_id, phase_id, attempt_id),
            )
            _check_cancelled(self._active_runs[self._db, run_id])
            if normalize:
                output = normalize(output)
            if verify_cycle:
                self._verify(run_id, phase_id, node, workflow, sandbox, verify_cycle)
        except RunCancelledError:
            raise
        except Exception as exc:
            _check_cancelled(self._active_runs[self._db, run_id])
            self.store.fail_attempt(
                attempt_id, f"{type(exc).__name__}: {exc}", usage=usage or getattr(exc, "usage", None),
                duration_ms=int((time.monotonic() - started) * 1000),
            )
            raise
        self.store.complete_branch_attempt(
            attempt_id, output, model_tier=tier, model_name=model, usage=usage,
            duration_ms=int((time.monotonic() - started) * 1000),
        )
        return output

    def _team_plan_approval(
        self, run_id: str, plan_id: str, plan: dict[str, Any],
    ) -> tuple[bool, str | None] | None:
        approval = self.store.get_latest_approval(run_id, plan_id)
        if approval is None:
            lines = [f"Team plan: {plan['strategy']}"]
            for task in plan["subtasks"]:
                member = task.get("harness") or task.get("tier") or "llm"
                agent = task.get("agent") or task.get("model") or "default"
                lines.append(f"{task['id']}. {task['title']} [{member}/{agent}]\n{task['prompt']}")
            self.store.request_approval(run_id, plan_id, "\n".join(lines))
            return True, None
        if approval["status"] == "pending":
            self.store.release_run(run_id, status="waiting_approval")
            return True, None
        if approval["status"] == "rejected":
            return False, "Team plan rejected by operator"
        return None

    def _run_team_workers(
        self, run_id: str, node_id: str, node: NodeSpec, workflow: WorkflowSpec,
        sandbox: ToolSandbox, tasks: list[dict[str, Any]], saved: dict[str, Any], context: dict[str, Any],
    ) -> dict[str, Any]:
        pending = []
        outputs = {}
        for task in tasks:
            phase_id = f"{node_id}::worker::{task['id']}"
            if phase_id in saved:
                outputs[task["id"]] = saved[phase_id]
            else:
                self.store.mark_running_attempts_interrupted(run_id, phase_id, "execute")
                pending.append((phase_id, task))

        def run_worker(phase_id: str, task: dict[str, Any]) -> Any:
            prompt = task["prompt"]
            for cycle in range(1, node.verify_max_retries + 2):
                try:
                    return self._run_team_attempt(
                        run_id, phase_id, task, prompt, node, workflow, sandboxes[task["id"]],
                        verify_cycle=cycle,
                    )
                except _VerificationError as exc:
                    if cycle > node.verify_max_retries:
                        raise
                    prompt = _repair_prompt(task["prompt"], str(exc))

        if pending:
            self._check_budget(run_id, workflow)
            sandboxes = self._worker_sandboxes(
                run_id, node, workflow, sandbox, context, [task["id"] for _, task in pending],
            )
            with ThreadPoolExecutor(max_workers=min(node.max_concurrency, len(pending))) as pool:
                futures = {
                    task["id"]: pool.submit(run_worker, phase_id, task)
                    for phase_id, task in pending
                }
                for sub_id, future in futures.items():
                    try:
                        outputs[sub_id] = future.result()
                    except RunCancelledError:
                        raise
                    except Exception as exc:
                        _check_cancelled(self._active_runs[self._db, run_id])
                        raise RuntimeError(f"Subtask '{sub_id}' failed: {exc}") from exc
        return {task["id"]: outputs[task["id"]] for task in tasks}

    def _execute_auto_team_node(
        self, run_id: str, node_id: str, node: NodeSpec, workflow: WorkflowSpec,
        sandbox: ToolSandbox, context: dict[str, Any],
    ) -> tuple[bool, str | None]:
        saved = {
            a["node_id"]: a["output"] for a in self.store.get_succeeded_execute_attempts(run_id)
            if a["node_id"].startswith(f"{node_id}::")
        }
        planner = {"harness": node.planner_harness, "model": node.planner_model}
        plan_id, synth_id = f"{node_id}::plan", f"{node_id}::synthesize"
        try:
            env = self._eval_env(context)
            goal = _render_prompt(node, env)
            if node.system:
                node = node.model_copy(update={"system": str(render_value(node.system, env))})
            if plan_id in saved:
                plan = saved[plan_id]
            else:
                self.store.mark_running_attempts_interrupted(run_id, plan_id, "execute")
                roster = _team_roster(node, workflow)
                if not roster:
                    return False, "No available team workers"
                prompt = (
                    f"Plan 1 to {node.max_subtasks} independent subtasks for this goal: {goal}\n"
                    f"Assign each to a worker from this roster: {json.dumps(roster, ensure_ascii=False)}\n"
                    'Return only JSON: {"strategy":"...", "subtasks":[{"id":"sub_1", "title":"...", '
                    '"harness":"...", "agent":null, "model":null, "prompt":"self-contained instructions"}]}'
                )
                plan = self._run_team_attempt(
                    run_id, plan_id, planner, prompt, node, workflow, sandbox,
                    lambda raw: _normalize_team_plan(raw, roster, node.max_subtasks),
                )
            if node.require_plan_approval:
                gate = self._team_plan_approval(run_id, plan_id, plan)
                if gate is not None:
                    return gate

            outputs = self._run_team_workers(
                run_id, node_id, node, workflow, sandbox, plan["subtasks"], saved, context,
            )
            _check_cancelled(self._active_runs[self._db, run_id])
            if synth_id in saved:
                summary = saved[synth_id]
            else:
                self.store.mark_running_attempts_interrupted(run_id, synth_id, "execute")
                prompt = (
                    f"Synthesize a final answer for this goal: {goal}\n"
                    f"Strategy: {plan['strategy']}\nWorker outputs: {json.dumps(outputs, ensure_ascii=False)}"
                )
                summary = self._run_team_attempt(run_id, synth_id, planner, prompt, node, workflow, sandbox)
        except RunCancelledError:
            raise
        except Exception as exc:
            _check_cancelled(self._active_runs[self._db, run_id])
            return False, str(exc)

        output = {
            "strategy": plan["strategy"], "subtasks": plan["subtasks"],
            "worker_outputs": outputs, "final_summary": summary,
        }
        parents = self.store.list_attempts(run_id, node_id, "execute")
        parent_id = self._start_execute(workflow, AttemptStart(
            run_id, node_id, "execute", len(parents) + 1, {"goal": goal},
        ))
        try:
            validate_output_schema(output, node.output_schema)
            context["steps"][node_id] = output
            next_node = self._select_next_node(node, context, output)
        except RunCancelledError:
            raise
        except Exception as exc:
            _check_cancelled(self._active_runs[self._db, run_id])
            self.store.fail_attempt(parent_id, str(exc))
            return False, str(exc)
        self.store.complete_attempt_and_advance(StepCompletion(
            attempt_id=parent_id, run_id=run_id, output_data=output,
            new_context=context, next_node_id=next_node,
            run_status="running" if next_node is not None else "succeeded",
        ))
        return True, None

    def _execute_agent_node(
        self,
        run_id: str,
        node_id: str,
        node: NodeSpec,
        workflow: WorkflowSpec,
        sandbox: ToolSandbox,
        context: dict[str, Any],
    ) -> tuple[bool, str | None]:
        transcript: list[dict[str, Any]] = []
        env = self._eval_env(context)
        for turn in range(1, node.max_turns + 1):
            _check_cancelled(self._active_runs[self._db, run_id])
            turn_node_id = f"{node_id}::turn_{turn}"
            attempts = self.store.list_attempts(run_id, turn_node_id, "execute")
            saved = next((a for a in attempts if a["status"] == "succeeded"), None)
            if saved:
                record = saved["output"]
                if record["action"] == "final":
                    break
                transcript.append(record)
                continue

            self.store.mark_running_attempts_interrupted(run_id, turn_node_id, "execute")
            approval = self.store.get_latest_approval(run_id, turn_node_id)
            if approval and approval["status"] == "pending":
                self.store.release_run(run_id, status="waiting_approval")
                return True, None

            attempt_id = None
            self._check_budget(run_id, workflow)
            proposal = AttemptStart(run_id, turn_node_id, "execute", len(attempts) + 1)
            started = time.monotonic()
            try:
                prompt = (
                    f"{_render_prompt(node, env)}\n"
                    'Return one JSON object: {"action":"tool","tool":"<name>","args":{}} '
                    'or {"action":"final","answer":<value>}.\n'
                    f"Allowed tools: {json.dumps(node.allowed_tools)}\n"
                    f"Transcript: {json.dumps(transcript, ensure_ascii=False)}"
                )
                system = str(render_value(node.system, env)) if node.system else None
                route = select_route(node, prompt, workflow, failed_tier=None)
                proposal = AttemptStart(
                    run_id, turn_node_id, "execute", len(attempts) + 1,
                    {"prompt": prompt, "system": system}, route.tier, route.endpoint.model,
                )
                usage = None
                rollback_meta = None
                if approval and approval["status"] == "rejected":
                    raise ApprovalRejectedError(f"Turn '{turn_node_id}' rejected at approval gate")
                # Replay the approved call. Redacted arguments must be regenerated and matched.
                record = json.loads(approval["action_summary"]) if approval else None
                digest = record.get("sha256") if record else None
                if not approval or digest:
                    response = call_openai_compatible(
                        route.endpoint, prompt, system=system, expect_json=True, output_schema=None,
                    )
                    _check_cancelled(self._active_runs[self._db, run_id])
                    record = response["content"]
                    usage = response.get("usage")
                    if digest and hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest() != digest:
                        raise ApprovalRejectedError("Regenerated action differs from approved call")
                if not isinstance(record, dict):
                    raise ValueError("Agent response must be a JSON object")
                if record.get("action") == "final":
                    attempt_id = self.store.start_attempt(proposal)
                    validate_output_schema(record["answer"], node.output_schema)
                elif record.get("action") == "tool":
                    tool, args = record.get("tool"), record.get("args", {})
                    if tool not in node.allowed_tools:
                        raise ValueError(f"Tool '{tool}' is not allowed for agent '{node_id}'")
                    if not isinstance(args, dict):
                        raise ValueError("Agent tool args must be a JSON object")
                    if tool in node.high_risk_tools and approval is None:
                        summary = redact_secrets(record)
                        if summary != record:
                            summary["sha256"] = hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()
                        self.store.request_approval(
                            run_id, turn_node_id, json.dumps(summary, ensure_ascii=False),
                        )
                        return True, None
                    attempt_id = self.store.start_attempt(proposal)
                    result = sandbox.execute(
                        tool, args, timeout_sec=node.timeout_sec, capture_rollback=node.auto_rollback,
                        **self._sandbox_hooks(run_id, turn_node_id, attempt_id),
                    )
                    rollback_meta = result.rollback_meta
                    record["observation"] = result.output
                else:
                    raise ValueError("Agent action must be 'tool' or 'final'")
            except RunCancelledError:
                raise
            except Exception as exc:
                _check_cancelled(self._active_runs[self._db, run_id])
                error = f"{type(exc).__name__}: {exc}"
                if attempt_id is None:
                    attempt_id = self.store.start_attempt(proposal)
                self.store.fail_attempt(attempt_id, error)
                return False, error

            self.store.complete_branch_attempt(
                attempt_id, record, rollback_meta=rollback_meta, usage=usage,
                duration_ms=int((time.monotonic() - started) * 1000),
            )
            if record["action"] == "final":
                break
            transcript.append(redact_secrets(record))
        else:
            return False, f"Agent node '{node_id}' exceeded max_turns={node.max_turns}"

        # A crash between the final turn and parent commit only repeats this step.
        answer = record["answer"]
        context["steps"][node_id] = answer
        next_node = self._select_next_node(node, context, answer)
        parents = self.store.list_attempts(run_id, node_id, "execute")
        parent_id = self._start_execute(workflow, AttemptStart(
            run_id, node_id, "execute", len(parents) + 1, {"turns": turn},
        ))
        self.store.complete_attempt_and_advance(StepCompletion(
            attempt_id=parent_id, run_id=run_id, output_data=answer,
            new_context=context, next_node_id=next_node,
            run_status="running" if next_node is not None else "succeeded",
        ))
        return True, None

    def _execute_parallel_node(
        self,
        run_id: str,
        node_id: str,
        node: NodeSpec,
        workflow: WorkflowSpec,
        sandbox: ToolSandbox,
        context: dict[str, Any],
    ) -> tuple[bool, str | None]:
        snapshot = copy.deepcopy(context)
        outputs = {
            a["node_id"]: a["output"]
            for a in self.store.get_succeeded_execute_attempts(run_id)
            if a["node_id"] in node.branches
        }
        pending = [b for b in dict.fromkeys(node.branches) if b not in outputs]
        for b in pending:
            self.store.mark_running_attempts_interrupted(run_id, node_id=b, kind="execute")
            branch = workflow.nodes[b]
            if branch.requires_approval:
                approval = self.store.get_latest_approval(run_id, b)
                if approval is None:
                    summary = self._render_approval_summary(b, branch, snapshot)
                    self.store.request_approval(run_id, b, summary)
                    return True, None
                if approval["status"] == "pending":
                    self.store.release_run(run_id, status="waiting_approval")
                    return True, None
                if approval["status"] == "rejected":
                    return False, f"Branch '{b}' rejected at approval gate"

        def run_branch(b: str) -> tuple[bool, str | None]:
            return self._execute_node_with_retries(
                run_id, b, workflow.nodes[b], workflow, sandboxes[b], copy.deepcopy(snapshot),
                branch=True,
            )

        if pending:
            try:
                sandboxes = self._worker_sandboxes(run_id, node, workflow, sandbox, snapshot, pending)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                return False, str(exc)
            with ThreadPoolExecutor(max_workers=min(node.max_concurrency, len(pending))) as pool:
                results = list(pool.map(run_branch, pending))
            for b, (ok, error) in zip(pending, results):
                if not ok:
                    return False, f"Branch '{b}' failed: {error}"
                outputs[b] = self.store.list_attempts(run_id, node_id=b, kind="execute")[-1]["output"]

        _check_cancelled(self._active_runs[self._db, run_id])
        parallel_output = {b: outputs[b] for b in node.branches}
        attempts = self.store.list_attempts(run_id, node_id=node_id, kind="execute")
        attempt_id = self._start_execute(
            workflow,
            AttemptStart(run_id, node_id, "execute", len(attempts) + 1, {"branches": node.branches})
        )
        started = time.monotonic()
        try:
            validate_output_schema(parallel_output, node.output_schema)
            snapshot["steps"].update(parallel_output)
            snapshot["steps"][node_id] = parallel_output
            next_node = self._select_next_node(node, snapshot, parallel_output)
        except RunCancelledError:
            raise
        except Exception as exc:
            _check_cancelled(self._active_runs[self._db, run_id])
            error = f"{type(exc).__name__}: {exc}"
            self.store.fail_attempt(attempt_id, error, duration_ms=int((time.monotonic() - started) * 1000))
            return False, error
        self.store.complete_attempt_and_advance(
            StepCompletion(
                attempt_id=attempt_id,
                run_id=run_id,
                output_data=parallel_output,
                new_context=snapshot,
                next_node_id=next_node,
                run_status="running" if next_node is not None else "succeeded",
                duration_ms=int((time.monotonic() - started) * 1000),
            )
        )
        return True, None

    def _prepare_attempt(
        self,
        node: NodeSpec,
        workflow: WorkflowSpec,
        context: dict[str, Any],
        failed_tier: str | None,
        feedback: str | None = None,
    ) -> _PreparedAttempt:
        env = self._eval_env(context)
        if node.type == "llm":
            prompt = _render_prompt(node, env)
            system = str(render_value(node.system, env)) if node.system else None
            route = select_route(node, prompt, workflow, failed_tier=failed_tier)
            return _PreparedAttempt(
                input_data={"prompt": prompt, "system": system, "route_reason": route.reason},
                route=route,
                model_tier=route.tier,
                model_name=route.endpoint.model,
            )
        if node.type == "harness":
            assert node.harness is not None
            prompt = _render_prompt(node, env)
            if feedback:
                prompt = _repair_prompt(prompt, feedback)
            info, agent = resolve_harness_agent(
                node.harness, node.agent, project_dir=Path(workflow.sandbox.workspace_root).resolve()
            )
            body = None
            is_native_agy = node.harness == "antigravity" and agent and agent.get("scope") not in ("custom", "skill")
            if agent and node.harness != "claude" and not is_native_agy:
                if agent.get("path"):
                    body = load_agent_body(Path(agent["path"]))
                elif agent.get("prompt_body"):
                    body = str(agent["prompt_body"])[:8000]
            eff_model = node.model or (agent.get("model") if agent else None)
            cmd = build_harness_command(
                node.harness, info["binary_path"], prompt, model=eff_model,
                agent_name=node.agent, agent_body=body, extra_args=node.harness_args,
            )
            return _PreparedAttempt(
                input_data={"harness": node.harness, "agent": node.agent, "prompt": prompt, "cmd": cmd},
                model_tier=f"harness:{node.harness}",
                model_name=node.agent or node.model or info.get("default_model") or node.harness,
            )
        if node.type == "tool":
            return _PreparedAttempt(input_data={"tool": node.tool, "args": render_value(node.args, env)})
        return _PreparedAttempt(input_data={"set_context": render_value(node.set_context, env)})

    @staticmethod
    def _invoke_node(
        node: NodeSpec, prepared: _PreparedAttempt, sandbox: ToolSandbox, **hooks: Any,
    ) -> tuple[Any, dict[str, Any] | None, str | None, dict[str, Any] | None]:
        if node.type == "llm":
            assert prepared.route is not None
            llm_out = call_openai_compatible(
                prepared.route.endpoint,
                prepared.input_data["prompt"],
                system=prepared.input_data["system"],
                expect_json=node.expect_json,
                output_schema=node.output_schema,
            )
            return llm_out["content"], None, llm_out.get("model", prepared.model_name), llm_out.get("usage")

        if node.type == "harness":
            tool_res = sandbox.execute_harness(
                prepared.input_data["cmd"],
                timeout_sec=node.timeout_sec,
                output_schema=node.output_schema,
                parse_json=node.expect_json or node.output_schema is not None,
                **hooks,
            )
            return tool_res.output, None, prepared.model_name, None

        if node.type == "tool":
            assert node.tool is not None
            tool_res = sandbox.execute(
                node.tool,
                prepared.input_data["args"],
                timeout_sec=node.timeout_sec,
                output_schema=node.output_schema,
                capture_rollback=node.auto_rollback,
                **hooks,
            )
            return tool_res.output, tool_res.rollback_meta, None, None

        updates = prepared.input_data.get("set_context", {})
        output_data = {"status": "ok", "updated": updates}
        validate_output_schema(output_data, node.output_schema)
        return output_data, None, None, None

    def _execute_node_with_retries(
        self,
        run_id: str,
        node_id: str,
        node: NodeSpec,
        workflow: WorkflowSpec,
        sandbox: ToolSandbox,
        context: dict[str, Any],
        *,
        branch: bool = False,
    ) -> tuple[bool, str | None]:
        while True:
            _check_cancelled(self._active_runs[self._db, run_id])
            attempts = self.store.list_attempts(run_id, node_id=node_id, kind="execute")
            failed = [a for a in attempts if a["status"] == "failed"]
            interrupted = [a for a in attempts if a["status"] == "interrupted"]

            verification_errors = [a for a in failed if (a["error"] or "").startswith("_VerificationError:")]
            if len(verification_errors) > node.verify_max_retries:
                return False, verification_errors[-1]["error"]
            failures = len(failed) - len(verification_errors)
            if failures >= node.retry.max_attempts:
                return False, (failed[-1]["error"] if failed else "Max attempts exceeded")
            if len(interrupted) > MAX_CRASH_RECOVERIES_PER_NODE:
                return False, f"Node '{node_id}' exceeded max crash recovery limit"

            failed_tier = failed[-1]["model_tier"] if failed else None
            try:
                feedback = verification_errors[-1]["error"] if verification_errors else None
                prepared = self._prepare_attempt(node, workflow, context, failed_tier, feedback)
            except RunCancelledError:
                raise
            except Exception as exc:
                _check_cancelled(self._active_runs[self._db, run_id])
                if not branch:
                    raise
                prepared = _PreparedAttempt(input_data={})
                preparation_error = exc
            else:
                preparation_error = None

            # Persist 'running' BEFORE executing side effects
            attempt_id = self._start_execute(
                workflow,
                AttemptStart(
                    run_id=run_id,
                    node_id=node_id,
                    kind="execute",
                    attempt_no=len(attempts) + 1,
                    input_data=prepared.input_data,
                    model_tier=prepared.model_tier,
                    model_name=prepared.model_name,
                )
            )

            started = time.monotonic()
            try:
                if preparation_error is not None:
                    raise preparation_error
                output_data, rollback_meta, model_name, usage = self._invoke_node(
                    node, prepared, sandbox, **self._sandbox_hooks(run_id, node_id, attempt_id),
                )
                if node.type == "harness":
                    self._verify(run_id, node_id, node, workflow, sandbox, len(verification_errors) + 1)
                _check_cancelled(self._active_runs[self._db, run_id])
            except RunCancelledError:
                raise
            except Exception as exc:
                _check_cancelled(self._active_runs[self._db, run_id])
                err_msg = f"{type(exc).__name__}: {exc}"
                self.store.fail_attempt(
                    attempt_id,
                    err_msg,
                    duration_ms=int((time.monotonic() - started) * 1000),
                    usage=getattr(exc, "usage", None),
                    model_tier=prepared.model_tier,
                    model_name=prepared.model_name,
                )
                if isinstance(exc, _VerificationError):
                    if len(verification_errors) >= node.verify_max_retries:
                        return False, err_msg
                    continue
                if failures + 1 >= node.retry.max_attempts:
                    return False, err_msg
                if node.retry.backoff_sec > 0:
                    self._active_runs[self._db, run_id].wait(node.retry.backoff_sec)
                continue

            duration_ms = int((time.monotonic() - started) * 1000)
            if branch:
                self.store.complete_branch_attempt(
                    attempt_id, output_data, rollback_meta=rollback_meta,
                    model_tier=prepared.model_tier, model_name=model_name or prepared.model_name,
                    duration_ms=duration_ms, usage=usage,
                )
                return True, None

            new_context = copy.deepcopy(context)
            if node.type in ("router", "human_gate") and isinstance(
                prepared.input_data.get("set_context"), dict
            ):
                new_context.update(prepared.input_data["set_context"])
            new_context.setdefault("steps", {})[node_id] = output_data
            next_node = self._select_next_node(node, new_context, output_data)

            self.store.complete_attempt_and_advance(
                StepCompletion(
                    attempt_id=attempt_id,
                    run_id=run_id,
                    output_data=output_data,
                    rollback_meta=rollback_meta,
                    new_context=new_context,
                    next_node_id=next_node,
                    run_status="running" if next_node is not None else "succeeded",
                    model_tier=prepared.model_tier,
                    model_name=model_name or prepared.model_name,
                    duration_ms=duration_ms,
                    usage=usage,
                )
            )
            return True, None

    def _handle_failure(
        self, run_id: str, workflow: WorkflowSpec, sandbox: ToolSandbox, error_msg: str
    ) -> None:
        if not workflow.rollback_on_failure:
            if any(a["status"] == "rejected" for a in self.store.list_approvals(run_id)):
                self.discard_ready_worktrees(run_id)
            self.store.release_run(run_id, status="failed", error=error_msg)
            return

        # Transition durably into rolling_back BEFORE running compensations
        self.store.set_run_status(run_id, "rolling_back", error=error_msg)
        self._run_rollback(run_id, workflow, sandbox)

    def _ordered_succeeded_steps(self, run_id: str) -> list[dict[str, Any]]:
        seen: set[str] = set()
        ordered: list[dict[str, Any]] = []
        for step in self.store.get_succeeded_execute_attempts(run_id):
            if step["node_id"] not in seen:
                seen.add(step["node_id"])
                ordered.append(step)
        return ordered

    def _compensate_step(
        self,
        run_id: str,
        step: dict[str, Any],
        workflow: WorkflowSpec,
        context: dict[str, Any],
        sandbox: ToolSandbox,
    ) -> str | None:
        node_id = step["node_id"]
        node = workflow.nodes.get(node_id)
        rollback_meta = step.get("rollback_meta")
        compensate_spec = node.compensate if node is not None else None
        has_fs_snapshot = isinstance(rollback_meta, dict) and rollback_meta.get("type") == "fs_restore"
        if compensate_spec is None and not has_fs_snapshot:
            return None

        comp_attempts = self.store.list_attempts(run_id, node_id=node_id, kind="compensate")
        if any(a["status"] == "succeeded" for a in comp_attempts):
            return None

        self.store.mark_running_attempts_interrupted(run_id, node_id=node_id, kind="compensate")
        comp_attempts = self.store.list_attempts(run_id, node_id=node_id, kind="compensate")

        comp_input: dict[str, Any] = {}
        if compensate_spec is not None:
            env = self._eval_env(context, output=step.get("output"))
            comp_input = {
                "type": "explicit",
                "tool": compensate_spec.tool,
                "args": render_value(compensate_spec.args, env),
            }
        elif has_fs_snapshot:
            comp_input = {"type": "fs_restore", "meta": rollback_meta}

        attempt_id = self.store.start_attempt(
            AttemptStart(
                run_id=run_id,
                node_id=node_id,
                kind="compensate",
                attempt_no=len(comp_attempts) + 1,
                input_data=comp_input,
            )
        )

        try:
            outputs: dict[str, Any] = {}
            if compensate_spec is not None:
                res = sandbox.execute(
                    compensate_spec.tool,
                    comp_input["args"],
                    timeout_sec=compensate_spec.timeout_sec,
                    capture_rollback=False,
                    **self._sandbox_hooks(run_id, node_id, attempt_id),
                )
                outputs["explicit"] = res.output
            if has_fs_snapshot and rollback_meta is not None:
                outputs["fs_restore"] = restore_fs_snapshot(sandbox.workspace_root, rollback_meta)
            self.store.complete_compensation_attempt(attempt_id, output_data=outputs)
            return None
        except RunCancelledError:
            raise
        except Exception as exc:
            _check_cancelled(self._active_runs[self._db, run_id])
            err = f"{type(exc).__name__}: {exc}"
            self.store.fail_attempt(attempt_id, err)
            return f"{node_id}: {err}"

    def _run_rollback(
        self, run_id: str, workflow: WorkflowSpec, sandbox: ToolSandbox
    ) -> None:
        """Crash-safe Saga rollback: execute compensations in reverse order of succeeded steps."""
        run = self.store.get_run(run_id)
        assert run is not None
        context = run["context"]

        rollback_errors: list[str] = []
        for step in reversed(self._ordered_succeeded_steps(run_id)):
            _check_cancelled(self._active_runs[self._db, run_id])
            # Removing the isolated checkout compensates its changes without touching the main tree.
            if step["node_id"] in context.get("_worktrees", {}):
                continue
            err = self._compensate_step(run_id, step, workflow, context, sandbox)
            if err is not None:
                rollback_errors.append(err)

        rollback_errors.extend(self.discard_ready_worktrees(run_id))
        if rollback_errors:
            self.store.release_run(
                run_id,
                status="failed",
                error=f"Rollback encountered errors: {'; '.join(rollback_errors)}",
            )
            return
        self.store.release_run(run_id, status="rolled_back")

    @staticmethod
    def _eval_env(context: dict[str, Any], output: Any = None) -> dict[str, Any]:
        return {
            "context": context,
            "steps": context.get("steps", {}),
            "output": output,
        }

    def _select_next_node(
        self, node: NodeSpec, context: dict[str, Any], output: Any
    ) -> str | None:
        if not node.edges:
            return None
        env = self._eval_env(context, output=output)
        for edge in node.edges:
            if eval_condition(edge.when, env):
                return edge.to
        return None

    def _render_approval_summary(
        self, node_id: str, node: NodeSpec, context: dict[str, Any]
    ) -> str:
        env = self._eval_env(context)
        if node.approval_summary:
            return str(render_value(node.approval_summary, env))
        if node.type == "tool":
            rendered_args = render_value(node.args, env)
            return f"Execute tool '{node.tool}' at node '{node_id}' with args={rendered_args}"
        return f"Approve execution of node '{node_id}' (type={node.type})"

    def _build_result(self, run_id: str) -> RunResult:
        run = self.store.get_run(run_id)
        if run is None:
            raise KeyError(f"Run '{run_id}' not found")
        pending = None
        if run["status"] == "waiting_approval":
            pending = self.store.get_pending_approval(run_id)
            if pending is None and run["current_node_id"]:
                pending = self.store.get_latest_approval(run_id, run["current_node_id"])
        return RunResult(
            run_id=run["id"],
            status=run["status"],
            current_node_id=run["current_node_id"],
            context=run["context"],
            error=run["error"],
            pending_approval=pending,
        )
