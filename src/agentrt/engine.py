"""Durable DAG execution engine with checkpoint resume, HITL, and Saga rollback."""

from __future__ import annotations

import copy
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .router import RouteDecision, call_openai_compatible, select_route
from .sandbox import ToolSandbox, restore_fs_snapshot
from .schema import (
    NodeSpec,
    WorkflowSpec,
    eval_condition,
    render_value,
    validate_output_schema,
)
from .store import AttemptStart, SQLiteStore, StepCompletion

MAX_CRASH_RECOVERIES_PER_NODE = 5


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

    def __init__(self, store: SQLiteStore, snapshot_dir: str | Path | None = None) -> None:
        self.store = store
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
        ctx = copy.deepcopy(initial_context or {})
        ctx.setdefault("steps", {})
        self.store.create_run(
            rid,
            workflow.model_dump(mode="json"),
            initial_context=ctx,
        )
        return self.resume(rid)

    def resume(self, run_id: str) -> RunResult:
        run = self.store.acquire_run(run_id)
        workflow = WorkflowSpec.model_validate(run["workflow_snapshot"])
        sandbox = ToolSandbox(workflow.sandbox, self.snapshot_dir / run_id)

        try:
            # Terminal states return immediately
            if run["status"] in ("succeeded", "failed", "rolled_back"):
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
        except BaseException:
            # Best-effort release on clean Python exceptions (SIGKILL won't reach here; owner_pid handles it)
            current = self.store.get_run(run_id)
            if current and current["status"] not in ("waiting_approval", "succeeded", "failed", "rolled_back"):
                self.store.release_run(run_id)
            raise

    def _execute_loop(
        self, run_id: str, workflow: WorkflowSpec, sandbox: ToolSandbox
    ) -> RunResult:
        while True:
            run = self.store.get_run(run_id)
            assert run is not None
            node_id = run["current_node_id"]
            if node_id is None:
                self.store.release_run(run_id, status="succeeded")
                return self._build_result(run_id)

            node = workflow.nodes[node_id]
            context = run["context"]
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
            ok, err_msg = self._execute_node_with_retries(
                run_id, node_id, node, workflow, sandbox, context
            )
            if not ok:
                self._handle_failure(run_id, workflow, sandbox, err_msg or f"Node '{node_id}' failed")
                return self._build_result(run_id)

    def _prepare_attempt(
        self,
        node: NodeSpec,
        workflow: WorkflowSpec,
        context: dict[str, Any],
        failed_tier: str | None,
    ) -> _PreparedAttempt:
        env = self._eval_env(context)
        if node.type == "llm":
            prompt = str(render_value(node.prompt, env))
            system = str(render_value(node.system, env)) if node.system else None
            route = select_route(node, prompt, workflow, failed_tier=failed_tier)
            return _PreparedAttempt(
                input_data={"prompt": prompt, "system": system, "route_reason": route.reason},
                route=route,
                model_tier=route.tier,
                model_name=route.endpoint.model,
            )
        if node.type == "tool":
            return _PreparedAttempt(input_data={"tool": node.tool, "args": render_value(node.args, env)})
        return _PreparedAttempt(input_data={"set_context": render_value(node.set_context, env)})

    @staticmethod
    def _invoke_node(
        node: NodeSpec, prepared: _PreparedAttempt, sandbox: ToolSandbox
    ) -> tuple[Any, dict[str, Any] | None, str | None]:
        if node.type == "llm":
            assert prepared.route is not None
            llm_out = call_openai_compatible(
                prepared.route.endpoint,
                prepared.input_data["prompt"],
                system=prepared.input_data["system"],
                expect_json=node.expect_json,
                output_schema=node.output_schema,
            )
            return llm_out["content"], None, llm_out.get("model", prepared.model_name)

        if node.type == "tool":
            assert node.tool is not None
            tool_res = sandbox.execute(
                node.tool,
                prepared.input_data["args"],
                timeout_sec=node.timeout_sec,
                output_schema=node.output_schema,
                capture_rollback=node.auto_rollback,
            )
            return tool_res.output, tool_res.rollback_meta, None

        updates = prepared.input_data.get("set_context", {})
        output_data = {"status": "ok", "updated": updates}
        validate_output_schema(output_data, node.output_schema)
        return output_data, None, None

    def _execute_node_with_retries(
        self,
        run_id: str,
        node_id: str,
        node: NodeSpec,
        workflow: WorkflowSpec,
        sandbox: ToolSandbox,
        context: dict[str, Any],
    ) -> tuple[bool, str | None]:
        while True:
            attempts = self.store.list_attempts(run_id, node_id=node_id, kind="execute")
            failed = [a for a in attempts if a["status"] == "failed"]
            interrupted = [a for a in attempts if a["status"] == "interrupted"]

            if len(failed) >= node.retry.max_attempts:
                return False, (failed[-1]["error"] if failed else "Max attempts exceeded")
            if len(interrupted) > MAX_CRASH_RECOVERIES_PER_NODE:
                return False, f"Node '{node_id}' exceeded max crash recovery limit"

            failed_tier = failed[-1]["model_tier"] if failed else None
            prepared = self._prepare_attempt(node, workflow, context, failed_tier)

            # Persist 'running' BEFORE executing side effects
            attempt_id = self.store.start_attempt(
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

            try:
                output_data, rollback_meta, model_name = self._invoke_node(node, prepared, sandbox)
            except Exception as exc:
                err_msg = f"{type(exc).__name__}: {exc}"
                self.store.fail_attempt(
                    attempt_id,
                    err_msg,
                    model_tier=prepared.model_tier,
                    model_name=prepared.model_name,
                )
                if len(failed) + 1 >= node.retry.max_attempts:
                    return False, err_msg
                if node.retry.backoff_sec > 0:
                    time.sleep(node.retry.backoff_sec)
                continue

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
                )
            )
            return True, None

    def _handle_failure(
        self, run_id: str, workflow: WorkflowSpec, sandbox: ToolSandbox, error_msg: str
    ) -> None:
        if not workflow.rollback_on_failure:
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
                )
                outputs["explicit"] = res.output
            if has_fs_snapshot and rollback_meta is not None:
                outputs["fs_restore"] = restore_fs_snapshot(sandbox.workspace_root, rollback_meta)
            self.store.complete_compensation_attempt(attempt_id, output_data=outputs)
            return None
        except Exception as exc:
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
            err = self._compensate_step(run_id, step, workflow, context, sandbox)
            if err is not None:
                rollback_errors.append(err)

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
        assert run is not None
        pending = None
        if run["status"] == "waiting_approval" and run["current_node_id"]:
            pending = self.store.get_latest_approval(run_id, run["current_node_id"])
        return RunResult(
            run_id=run["id"],
            status=run["status"],
            current_node_id=run["current_node_id"],
            context=run["context"],
            error=run["error"],
            pending_approval=pending,
        )
