"""CLI entry point for agentrt."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import click

from .engine import DurableEngine, RunResult
from .schema import load_workflow
from .store import SQLiteStore

DEFAULT_DB = ".agentrt/runtime.db"


def _exit_code_for(result: RunResult) -> int:
    if result.status == "succeeded":
        return 0
    if result.status == "waiting_approval":
        return 2
    return 1


def _print_result(result: RunResult, db_path: str) -> None:
    click.echo(f"run_id: {result.run_id}")
    click.echo(f"status: {result.status}")
    if result.current_node_id:
        click.echo(f"current_node: {result.current_node_id}")
    if result.status == "waiting_approval" and result.pending_approval:
        click.echo(f"approval_required: {result.pending_approval['action_summary']}")
        click.echo(f"next: agentrt approve {result.run_id} --db {db_path} --resume")
    if result.error:
        click.echo(f"error: {result.error}", err=True)


@click.group()
def main() -> None:
    """agentrt: Lightweight CLI-first Durable Agent Runtime."""


@main.command()
@click.argument("workflow_path", type=click.Path(exists=True, dir_okay=False))
@click.option("--db", "db_path", default=DEFAULT_DB, show_default=True, help="SQLite database path.")
@click.option("--run-id", default=None, help="Optional explicit run ID.")
@click.option("--context", "context_json", default="{}", help="Initial context JSON object.")
def run(workflow_path: str, db_path: str, run_id: str | None, context_json: str) -> None:
    """Start a new durable workflow run."""
    wf = load_workflow(Path(workflow_path))
    initial_ctx = json.loads(context_json)
    if not isinstance(initial_ctx, dict):
        raise click.BadParameter("--context must be a JSON object")
    engine = DurableEngine(SQLiteStore(db_path))
    result = engine.start(wf, run_id=run_id, initial_context=initial_ctx)
    _print_result(result, db_path)
    sys.exit(_exit_code_for(result))


@main.command()
@click.argument("run_id")
@click.option("--db", "db_path", default=DEFAULT_DB, show_default=True, help="SQLite database path.")
def resume(run_id: str, db_path: str) -> None:
    """Resume an interrupted, paused, or rolling-back run from its latest checkpoint."""
    engine = DurableEngine(SQLiteStore(db_path))
    result = engine.resume(run_id)
    _print_result(result, db_path)
    sys.exit(_exit_code_for(result))


@main.command()
@click.argument("run_id")
@click.option("--db", "db_path", default=DEFAULT_DB, show_default=True, help="SQLite database path.")
@click.option("--comment", default=None, help="Optional approval note.")
@click.option("--resume/--no-resume", "do_resume", default=False, help="Immediately resume after approving.")
def approve(run_id: str, db_path: str, comment: str | None, do_resume: bool) -> None:
    """Approve a pending high-risk action."""
    store = SQLiteStore(db_path)
    approval = store.decide_pending_approval(run_id, "approved", comment=comment)
    click.echo(f"approved node '{approval['node_id']}' for run '{run_id}'")
    if do_resume:
        result = DurableEngine(store).resume(run_id)
        _print_result(result, db_path)
        sys.exit(_exit_code_for(result))


@main.command()
@click.argument("run_id")
@click.option("--db", "db_path", default=DEFAULT_DB, show_default=True, help="SQLite database path.")
@click.option("--comment", default=None, help="Optional rejection reason.")
@click.option("--resume/--no-resume", "do_resume", default=False, help="Immediately resume to trigger failure/rollback.")
def reject(run_id: str, db_path: str, comment: str | None, do_resume: bool) -> None:
    """Reject a pending high-risk action."""
    store = SQLiteStore(db_path)
    approval = store.decide_pending_approval(run_id, "rejected", comment=comment)
    click.echo(f"rejected node '{approval['node_id']}' for run '{run_id}'")
    if do_resume:
        result = DurableEngine(store).resume(run_id)
        _print_result(result, db_path)
        sys.exit(_exit_code_for(result))


@main.command()
@click.argument("run_id")
@click.option("--db", "db_path", default=DEFAULT_DB, show_default=True, help="SQLite database path.")
@click.option("--json-output", "as_json", is_flag=True, help="Output full run state as JSON.")
def status(run_id: str, db_path: str, as_json: bool) -> None:
    """Inspect a run's status, step attempts, and approvals."""
    store = SQLiteStore(db_path)
    run_row = store.get_run(run_id)
    if run_row is None:
        click.echo(f"Run '{run_id}' not found", err=True)
        sys.exit(1)
    attempts = store.list_attempts(run_id)
    approvals = store.list_approvals(run_id)
    if as_json:
        click.echo(
            json.dumps(
                {"run": run_row, "attempts": attempts, "approvals": approvals},
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    click.echo(f"run_id: {run_row['id']}  workflow: {run_row['workflow_name']}  status: {run_row['status']}")
    click.echo(f"current_node: {run_row['current_node_id']}")
    if run_row["error"]:
        click.echo(f"error: {run_row['error']}")
    click.echo("attempts:")
    for att in attempts:
        route_info = f" [{att['model_tier']}:{att['model_name']}]" if att["model_tier"] else ""
        click.echo(
            f"  - {att['node_id']} ({att['kind']} #{att['attempt_no']}): {att['status']}{route_info}"
        )
    if approvals:
        click.echo("approvals:")
        for app in approvals:
            click.echo(f"  - {app['node_id']}: {app['status']} ({app['action_summary']})")


@main.command(name="list")
@click.option("--db", "db_path", default=DEFAULT_DB, show_default=True, help="SQLite database path.")
@click.option("--limit", default=20, show_default=True)
def list_runs(db_path: str, limit: int) -> None:
    """List recent workflow runs."""
    store = SQLiteStore(db_path)
    for row in store.list_runs(limit=limit):
        click.echo(
            f"{row['id']}  {row['status']:<16}  {row['workflow_name']}  node={row['current_node_id']}"
        )


if __name__ == "__main__":
    main()
