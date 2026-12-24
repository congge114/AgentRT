"""CLI entry point for agentrt."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import click

from .engine import DurableEngine, RunResult
from .harnesses import discover_harnesses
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
@click.option("--project-dir", type=click.Path(exists=True, file_okay=False, path_type=Path),
              default=".", show_default=True)
@click.option("--json-output", is_flag=True)
def harnesses(project_dir: Path, json_output: bool) -> None:
    """List local coding harnesses, agents and skills."""
    report = discover_harnesses(project_dir=project_dir.resolve())
    if json_output:
        click.echo(json.dumps(report, ensure_ascii=False, indent=2))
        return
    for info in report["harnesses"]:
        click.echo(f"{info['id']}  {info['binary_path'] or 'not installed'}")
        if info["default_model"]:
            click.echo(f"  Default model  {info['default_model']}")
        for kind in ("agents", "skills"):
            for item in info[kind]:
                click.echo(f"  {kind[:-1]}  {item['name']}  {item['path']}")
    summary = report["summary"]
    click.echo(f"{summary['installed_harnesses']} installed, "
               f"{summary['total_agents']} agents, {summary['total_skills']} skills")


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
@click.argument("source_run_id")
@click.option("--from-node", "from_node_id", required=True)
@click.option("--db", "db_path", default=DEFAULT_DB, show_default=True)
@click.option("--new-run-id")
@click.option("--set-prompt")
@click.option("--resume/--no-resume", "do_resume", default=True)
def fork(
    source_run_id: str, from_node_id: str, db_path: str, new_run_id: str | None,
    set_prompt: str | None, do_resume: bool,
) -> None:
    """Fork a run at a checkpoint and optionally resume the new run."""
    engine = DurableEngine(SQLiteStore(db_path))
    overrides = {from_node_id: {"prompt": set_prompt}} if set_prompt is not None else None
    try:
        result = engine.fork(
            source_run_id, from_node_id, new_run_id=new_run_id,
            node_overrides=overrides, auto_resume=do_resume,
        )
    except (KeyError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    _print_result(result, db_path)
    if do_resume:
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
    summary = store.get_run_summary(run_id)
    if summary is None:
        click.echo(f"Run '{run_id}' not found", err=True)
        sys.exit(1)
    if as_json:
        click.echo(json.dumps(summary, ensure_ascii=False, indent=2))
        return
    run_row = summary["run"]
    attempts = summary["attempts"]
    approvals = summary["approvals"]
    metrics = summary["metrics"]
    click.echo(f"run_id: {run_row['id']}  workflow: {run_row['workflow_name']}  status: {run_row['status']}")
    click.echo(f"current_node: {run_row['current_node_id']}")
    if run_row["error"]:
        click.echo(f"error: {run_row['error']}")
    click.echo(f"total_duration_ms: {metrics['total_duration_ms']}  total_tokens: {metrics['total_tokens']}")
    click.echo("attempts:")
    for att in attempts:
        route_info = f" [{att['model_tier']}:{att['model_name']}]" if att["model_tier"] else ""
        click.echo(
            f"  - {att['node_id']} ({att['kind']} #{att['attempt_no']}): {att['status']}{route_info}"
            f"  duration_ms: {att['duration_ms']}"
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


@main.command()
@click.option("--db", "db_path", default=DEFAULT_DB, show_default=True, help="SQLite database path.")
@click.option("--port", default=0, show_default=True, help="Port for local UI server (0 = auto).")
@click.option("--browser", is_flag=True, help="Open in default web browser instead of native window.")
def ui(db_path: str, port: int, browser: bool) -> None:
    """Launch the AgentRT desktop visual console."""
    from .desktop import launch_desktop

    launch_desktop(db_path=db_path, port=port, open_browser=browser)


if __name__ == "__main__":
    main()
