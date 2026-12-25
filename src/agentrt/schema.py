"""Workflow schema, safe AST expression evaluator, and template rendering."""

from __future__ import annotations

import ast
import operator
import re
from pathlib import Path
from typing import Any, Literal

import yaml
from jsonschema import ValidationError as JsonSchemaValidationError
from jsonschema import validate as jsonschema_validate
from pydantic import BaseModel, Field, model_validator

TEMPLATE_PATTERN = re.compile(r"\{\{\s*([^}]+?)\s*\}\}")


class OutputValidationError(ValueError):
    """Raised when LLM or tool output fails JSON parsing or schema validation."""


def validate_output_schema(data: Any, schema: dict[str, Any] | None) -> Any:
    """Validate structured data against a JSON Schema if provided."""
    if schema is None:
        return data
    try:
        jsonschema_validate(instance=data, schema=schema)
    except JsonSchemaValidationError as exc:
        raise OutputValidationError(f"Output schema validation failed: {exc.message}") from exc
    return data


class RetrySpec(BaseModel):
    max_attempts: int = Field(default=1, ge=1, le=20)
    backoff_sec: float = Field(default=0.0, ge=0.0, le=60.0)


class ModelEndpointSpec(BaseModel):
    base_url: str
    model: str
    api_key_env: str | None = None
    timeout_sec: float = Field(default=30.0, gt=0.0)


class RoutingPolicySpec(BaseModel):
    local_max_chars: int = Field(default=2000, ge=1)
    cloud_for_structured: bool = False


class SandboxSpec(BaseModel):
    workspace_root: str = "."
    allowed_commands: list[str] = Field(default_factory=list)
    allowed_env: list[str] = Field(default_factory=lambda: ["PATH", "HOME", "LANG"])
    default_timeout_sec: float = Field(default=15.0, gt=0.0)
    max_output_bytes: int = Field(default=65536, ge=256)
    os_isolation: Literal["none", "macos_seatbelt"] = "none"
    allow_network: bool = True


class CompensateSpec(BaseModel):
    tool: Literal["fs_write", "fs_delete", "exec"]
    args: dict[str, Any] = Field(default_factory=dict)
    timeout_sec: float | None = None


class EdgeSpec(BaseModel):
    to: str
    when: str | None = None


class NodeSpec(BaseModel):
    type: Literal["llm", "tool", "human_gate", "router", "parallel", "agent", "harness", "auto_team"]
    branches: list[str] = Field(default_factory=list)
    max_concurrency: int = Field(default=4, ge=1, le=32)
    isolate_worktrees: bool = False
    verify_command: list[str] | str | None = None
    verify_max_retries: int = Field(default=1, ge=0, le=3)
    retry: RetrySpec = Field(default_factory=RetrySpec)
    requires_approval: bool = False
    approval_summary: str | None = None
    output_schema: dict[str, Any] | None = None
    edges: list[EdgeSpec] = Field(default_factory=list)

    # LLM node fields
    system: str | None = None
    prompt: str | None = None
    tier: Literal["auto", "local", "cloud"] = "auto"
    complexity: Literal["low", "high"] = "low"
    escalate_to_cloud_on_retry: bool = True
    expect_json: bool = False
    max_turns: int = Field(default=5, ge=1, le=20)
    allowed_tools: list[str] = Field(default_factory=lambda: ["fs_read", "fs_write", "exec"])
    high_risk_tools: list[str] = Field(default_factory=lambda: ["fs_delete"])

    # Harness node fields
    harness: str | None = None
    agent: str | None = None
    model: str | None = None
    harness_args: list[str] = Field(default_factory=list)

    # Auto-team node fields
    team_workers: list[dict[str, Any]] = Field(default_factory=list)
    max_subtasks: int = Field(default=4, ge=1, le=8)
    planner_harness: str | None = None
    planner_model: str | None = None
    require_plan_approval: bool = False

    # Tool node fields
    tool: Literal["fs_read", "fs_write", "fs_delete", "exec"] | None = None
    args: dict[str, Any] = Field(default_factory=dict)
    timeout_sec: float | None = None
    auto_rollback: bool = True
    compensate: CompensateSpec | None = None

    # Router / context update fields
    set_context: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_node(self) -> "NodeSpec":
        if self.type == "llm" and not self.prompt:
            raise ValueError("LLM node requires 'prompt'")
        if self.type == "agent" and not self.prompt:
            raise ValueError("Agent node requires 'prompt'")
        if self.type == "auto_team" and not self.prompt:
            raise ValueError("Auto-team node requires 'prompt'")
        if self.type == "harness" and (not self.harness or not self.prompt):
            raise ValueError("Harness node requires 'harness' and 'prompt'")
        if self.type == "tool" and not self.tool:
            raise ValueError("Tool node requires 'tool'")
        if self.type == "parallel" and not self.branches:
            raise ValueError("Parallel node requires non-empty 'branches'")
        if self.type == "human_gate":
            self.requires_approval = True
        if self.output_schema is not None and self.type == "llm":
            self.expect_json = True
        return self


class BudgetSpec(BaseModel):
    max_total_tokens: int | None = Field(default=None, ge=1)
    max_steps: int | None = Field(default=None, ge=1)


class WorkflowSpec(BaseModel):
    name: str
    entry: str
    budget: BudgetSpec | None = None
    rollback_on_failure: bool = True
    models: dict[str, ModelEndpointSpec] = Field(default_factory=dict)
    routing: RoutingPolicySpec = Field(default_factory=RoutingPolicySpec)
    sandbox: SandboxSpec = Field(default_factory=SandboxSpec)
    nodes: dict[str, NodeSpec]

    @model_validator(mode="after")
    def _validate_graph(self) -> "WorkflowSpec":
        if self.entry not in self.nodes:
            raise ValueError(f"Entry node '{self.entry}' not found in nodes")
        for node_id, node in self.nodes.items():
            if node.type == "parallel":
                for branch_id in node.branches:
                    branch = self.nodes.get(branch_id)
                    if branch is None or branch.type in ("parallel", "human_gate", "agent", "auto_team"):
                        raise ValueError(f"Node '{node_id}' has invalid branch '{branch_id}'")
            for edge in node.edges:
                if edge.to not in self.nodes:
                    raise ValueError(
                        f"Node '{node_id}' edge targets unknown node '{edge.to}'"
                    )
        return self


def load_workflow(path: str | Path) -> WorkflowSpec:
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("Workflow YAML must be a mapping at top level")
    return WorkflowSpec.model_validate(raw)


# --- Safe AST Expression Evaluator (no eval()) ---

_COMPARE_OPS = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.In: lambda a, b: a in b,
    ast.NotIn: lambda a, b: a not in b,
}


def _eval_ast(node: ast.AST, env: dict[str, Any]) -> Any:
    if isinstance(node, ast.Expression):
        return _eval_ast(node.body, env)
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        if node.id in env:
            return env[node.id]
        raise KeyError(f"Unknown identifier '{node.id}' in expression")
    if isinstance(node, ast.Attribute):
        target = _eval_ast(node.value, env)
        if isinstance(target, dict) and node.attr in target:
            return target[node.attr]
        raise KeyError(f"Missing attribute '{node.attr}'")
    if isinstance(node, ast.Subscript):
        target = _eval_ast(node.value, env)
        key = _eval_ast(node.slice, env)
        return target[key]
    if isinstance(node, ast.List):
        return [_eval_ast(e, env) for e in node.elts]
    if isinstance(node, ast.Tuple):
        return tuple(_eval_ast(e, env) for e in node.elts)
    if isinstance(node, ast.UnaryOp):
        val = _eval_ast(node.operand, env)
        if isinstance(node.op, ast.Not):
            return not val
        if isinstance(node.op, ast.USub):
            return -val
        raise ValueError(f"Unsupported unary op: {type(node.op).__name__}")
    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            res: Any = True
            for val_node in node.values:
                res = _eval_ast(val_node, env)
                if not res:
                    return res
            return res
        if isinstance(node.op, ast.Or):
            res = False
            for val_node in node.values:
                res = _eval_ast(val_node, env)
                if res:
                    return res
            return res
    if isinstance(node, ast.Compare):
        left = _eval_ast(node.left, env)
        for op, comparator in zip(node.ops, node.comparators):
            op_fn = _COMPARE_OPS.get(type(op))
            if op_fn is None:
                raise ValueError(f"Unsupported comparison: {type(op).__name__}")
            right = _eval_ast(comparator, env)
            if not op_fn(left, right):
                return False
            left = right
        return True
    raise ValueError(f"Disallowed AST node in expression: {type(node).__name__}")


def eval_expression(expr: str, env: dict[str, Any]) -> Any:
    """Safely evaluate a restricted expression against env."""
    tree = ast.parse(expr.strip(), mode="eval")
    return _eval_ast(tree, env)


def eval_condition(expr: str | None, env: dict[str, Any]) -> bool:
    """Evaluate an edge condition; None always evaluates to True."""
    if expr is None:
        return True
    try:
        return bool(eval_expression(expr, env))
    except KeyError:
        return False


def render_value(value: Any, env: dict[str, Any]) -> Any:
    """Recursively render {{ expr }} placeholders in strings, lists, and dicts."""
    if isinstance(value, str):
        full_match = TEMPLATE_PATTERN.fullmatch(value.strip())
        if full_match and value.strip() == value:
            return eval_expression(full_match.group(1), env)

        def _replace(match: re.Match[str]) -> str:
            resolved = eval_expression(match.group(1), env)
            return str(resolved)

        return TEMPLATE_PATTERN.sub(_replace, value)
    if isinstance(value, list):
        return [render_value(item, env) for item in value]
    if isinstance(value, dict):
        return {k: render_value(v, env) for k, v in value.items()}
    return value
