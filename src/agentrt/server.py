"""Local FastAPI server powering the AgentRT desktop visual console."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import yaml
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__
from .engine import DurableEngine
from .schema import WorkflowSpec
from .store import RunLockedError, SQLiteStore


def _resolve_ui_dir() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        candidate = Path(sys._MEIPASS) / "agentrt" / "ui"  # type: ignore[attr-defined]
        if candidate.exists():
            return candidate
    return Path(__file__).resolve().parent / "ui"


def _default_workspace(db_path: Path) -> Path:
    ws = db_path.parent / "workspaces"
    ws.mkdir(parents=True, exist_ok=True)
    return ws


def _build_presets(workspace_root: Path) -> list[dict[str, str]]:
    ws = str(workspace_root)
    return [
        {
            "id": "parallel_fanout",
            "title": "并行多 Agent 分支 (Fan-out / Fan-in)",
            "description": "并发执行 3 个沙盒研究节点，汇总产物并记录耗时指标。",
            "yaml": yaml.safe_dump(
                {
                    "name": "parallel-multi-agent-demo",
                    "entry": "research_fanout",
                    "rollback_on_failure": True,
                    "sandbox": {
                        "workspace_root": ws,
                        "allowed_commands": ["python3"],
                        "allowed_env": ["PATH", "HOME", "LANG"],
                        "default_timeout_sec": 15,
                    },
                    "nodes": {
                        "research_fanout": {
                            "type": "parallel",
                            "branches": ["agent_code", "agent_sec", "agent_perf"],
                            "max_concurrency": 3,
                            "edges": [{"to": "synthesize"}],
                        },
                        "agent_code": {
                            "type": "tool",
                            "tool": "fs_write",
                            "args": {"path": "parallel/code.txt", "content": "Architecture OK"},
                        },
                        "agent_sec": {
                            "type": "tool",
                            "tool": "fs_write",
                            "args": {"path": "parallel/sec.txt", "content": "Sandbox Verified"},
                        },
                        "agent_perf": {
                            "type": "tool",
                            "tool": "fs_write",
                            "args": {"path": "parallel/perf.txt", "content": "WAL Latency < 2ms"},
                        },
                        "synthesize": {
                            "type": "tool",
                            "tool": "fs_write",
                            "args": {
                                "path": "parallel/summary.txt",
                                "content": "Merged branches: {{ steps.agent_code.path }}, {{ steps.agent_sec.path }}, {{ steps.agent_perf.path }}",
                            },
                        },
                    },
                },
                sort_keys=False,
                allow_unicode=True,
            ),
        },
        {
            "id": "hitl_gate",
            "title": "高危操作人工审批 (HITL Gate)",
            "description": "先写入预备产物，随后在高危部署节点自动挂起落盘，等待桌面端一键批准或拒绝。",
            "yaml": yaml.safe_dump(
                {
                    "name": "hitl-approval-demo",
                    "entry": "prepare_release",
                    "rollback_on_failure": True,
                    "sandbox": {
                        "workspace_root": ws,
                        "allowed_commands": ["python3"],
                        "default_timeout_sec": 15,
                    },
                    "nodes": {
                        "prepare_release": {
                            "type": "tool",
                            "tool": "fs_write",
                            "args": {"path": "hitl/release_notes.md", "content": "# Release v0.2\nReady."},
                            "edges": [{"to": "deploy_prod"}],
                        },
                        "deploy_prod": {
                            "type": "tool",
                            "tool": "fs_write",
                            "requires_approval": True,
                            "approval_summary": "即将写入生产发布标记 hitl/PROD_DEPLOYED.flag（前置产物：{{ steps.prepare_release.path }}），是否放行？",
                            "args": {"path": "hitl/PROD_DEPLOYED.flag", "content": "DEPLOYED"},
                        },
                    },
                },
                sort_keys=False,
                allow_unicode=True,
            ),
        },
        {
            "id": "saga_rollback",
            "title": "失败自动回滚 (Saga Rollback)",
            "description": "依次写入两个文件后在第 3 步触发故障，引擎自动按逆序恢复快照并删除临时文件。",
            "yaml": yaml.safe_dump(
                {
                    "name": "saga-rollback-demo",
                    "entry": "step_1_write",
                    "rollback_on_failure": True,
                    "sandbox": {
                        "workspace_root": ws,
                        "allowed_commands": ["python3"],
                        "default_timeout_sec": 15,
                    },
                    "nodes": {
                        "step_1_write": {
                            "type": "tool",
                            "tool": "fs_write",
                            "args": {"path": "saga/config.json", "content": "{\"version\": 2}"},
                            "edges": [{"to": "step_2_temp"}],
                        },
                        "step_2_temp": {
                            "type": "tool",
                            "tool": "fs_write",
                            "args": {"path": "saga/staging.tmp", "content": "partial"},
                            "edges": [{"to": "step_3_fail"}],
                        },
                        "step_3_fail": {
                            "type": "tool",
                            "tool": "fs_read",
                            "args": {"path": "saga/non_existent_required_file.txt"},
                        },
                    },
                },
                sort_keys=False,
                allow_unicode=True,
            ),
        },
    ]


class StartRunRequest(BaseModel):
    workflow_yaml: str
    run_id: str | None = None
    context: dict[str, Any] = Field(default_factory=dict)


class DecisionRequest(BaseModel):
    comment: str | None = None
    resume: bool = True


def _spawn_background(target, *args: Any) -> None:
    threading.Thread(target=target, args=args, daemon=True).start()


def _cli_command_prefix() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--cli"]
    return [sys.executable, "-m", "agentrt.cli"]


def create_app(db_path: str | Path) -> FastAPI:
    db_file = Path(db_path).expanduser().resolve()
    store = SQLiteStore(db_file)
    engine = DurableEngine(store)
    ui_dir = _resolve_ui_dir()
    workspace_root = _default_workspace(db_file)

    app = FastAPI(title="AgentRT Desktop Console", version=__version__)
    if ui_dir.exists():
        app.mount("/assets", StaticFiles(directory=str(ui_dir)), name="assets")

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(str(ui_dir / "index.html"))

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {
            "ok": True,
            "version": __version__,
            "db_path": str(db_file),
            "workspace_root": str(workspace_root),
        }

    @app.get("/api/presets")
    def presets() -> dict[str, Any]:
        return {"presets": _build_presets(workspace_root)}

    @app.get("/api/runs")
    def list_runs(limit: int = 40) -> dict[str, Any]:
        runs = store.list_runs(limit=limit)
        items = []
        for row in runs:
            summary = store.get_run_summary(row["id"])
            items.append(
                {
                    "id": row["id"],
                    "workflow_name": row["workflow_name"],
                    "status": row["status"],
                    "current_node_id": row["current_node_id"],
                    "updated_at": row["updated_at"],
                    "metrics": summary["metrics"] if summary else {},
                }
            )
        return {"runs": items}

    @app.get("/api/runs/{run_id}")
    def get_run(run_id: str) -> dict[str, Any]:
        summary = store.get_run_summary(run_id)
        if summary is None:
            raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found")
        return summary

    @app.post("/api/runs")
    def start_run(req: StartRunRequest) -> dict[str, Any]:
        try:
            raw = yaml.safe_load(req.workflow_yaml)
            if not isinstance(raw, dict):
                raise ValueError("Workflow YAML must be a mapping")
            wf = WorkflowSpec.model_validate(raw)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid workflow YAML: {exc}") from exc

        run_id = req.run_id or f"run_{uuid.uuid4().hex[:10]}"
        ctx = dict(req.context)
        ctx.setdefault("steps", {})
        try:
            store.create_run(run_id, wf.model_dump(mode="json"), initial_context=ctx)
        except Exception as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        def _worker() -> None:
            try:
                engine.resume(run_id)
            except Exception:
                pass

        _spawn_background(_worker)
        return {"run_id": run_id, "status": "running"}

    @app.post("/api/runs/{run_id}/resume")
    def resume_run(run_id: str) -> dict[str, Any]:
        if store.get_run(run_id) is None:
            raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found")

        # Unblock any SIGKILL demo hold flag if present
        demo_flag = workspace_root / f"sigkill_{run_id}" / "block.flag"
        if demo_flag.exists():
            demo_flag.unlink(missing_ok=True)

        def _worker() -> None:
            try:
                engine.resume(run_id)
            except RunLockedError:
                pass
            except Exception:
                pass

        _spawn_background(_worker)
        return {"run_id": run_id, "status": "resuming"}

    @app.post("/api/runs/{run_id}/approve")
    def approve_run(run_id: str, req: DecisionRequest) -> dict[str, Any]:
        try:
            approval = store.decide_pending_approval(run_id, "approved", comment=req.comment)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if req.resume:
            _spawn_background(engine.resume, run_id)
        return {"run_id": run_id, "approval": approval, "resumed": req.resume}

    @app.post("/api/runs/{run_id}/reject")
    def reject_run(run_id: str, req: DecisionRequest) -> dict[str, Any]:
        try:
            approval = store.decide_pending_approval(run_id, "rejected", comment=req.comment)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if req.resume:
            _spawn_background(engine.resume, run_id)
        return {"run_id": run_id, "approval": approval, "resumed": req.resume}

    @app.post("/api/demo/sigkill")
    def demo_sigkill() -> dict[str, Any]:
        """Run a real subprocess, SIGKILL it mid-step_2, leaving a live resumable checkpoint."""
        run_id = f"sigkill_{uuid.uuid4().hex[:8]}"
        demo_ws = workspace_root / f"sigkill_{run_id}"
        demo_ws.mkdir(parents=True, exist_ok=True)
        block_flag = demo_ws / "block.flag"
        started_flag = demo_ws / "step2.started"
        block_flag.write_text("hold", encoding="utf-8")

        step1_cmd = (
            "import json, pathlib; "
            "pathlib.Path('step1_runs.log').open('a').write('ran\\n'); "
            "print(json.dumps({'token': 'checkpoint-ok'}))"
        )
        step2_cmd = (
            "import json, pathlib, time; "
            "pathlib.Path('step2.started').write_text('1'); "
            "\nwhile pathlib.Path('block.flag').exists():\n"
            "    time.sleep(0.05)\n"
            "print(json.dumps({'stage': 'step2_recovered'}))"
        )
        wf_dict = {
            "name": "live-sigkill-recovery-demo",
            "entry": "step_1",
            "sandbox": {
                "workspace_root": str(demo_ws),
                "allowed_commands": ["python3"],
                "allowed_env": ["PATH", "HOME", "LANG"],
                "default_timeout_sec": 30,
            },
            "nodes": {
                "step_1": {
                    "type": "tool",
                    "tool": "exec",
                    "args": {"cmd": ["python3", "-c", step1_cmd], "parse_json": True},
                    "edges": [{"to": "step_2"}],
                },
                "step_2": {
                    "type": "tool",
                    "tool": "exec",
                    "args": {"cmd": ["python3", "-c", step2_cmd], "parse_json": True},
                    "edges": [{"to": "step_3_finish"}],
                },
                "step_3_finish": {
                    "type": "tool",
                    "tool": "fs_write",
                    "args": {
                        "path": "recovered.txt",
                        "content": "Recovered after SIGKILL -> {{ steps.step_1.token }} / {{ steps.step_2.stage }}",
                    },
                },
            },
        }
        wf_path = demo_ws / "workflow.yaml"
        wf_path.write_text(yaml.safe_dump(wf_dict), encoding="utf-8")

        env = os.environ.copy()
        if not getattr(sys, "frozen", False):
            src_dir = str(Path(__file__).resolve().parents[1])
            existing = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{existing}" if existing else src_dir

        proc = subprocess.Popen(
            [*_cli_command_prefix(), "run", str(wf_path), "--db", str(db_file), "--run-id", run_id],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if started_flag.exists():
                break
            if proc.poll() is not None:
                stderr = proc.stderr.read() if proc.stderr else ""
                raise HTTPException(status_code=500, detail=f"Demo worker exited early: {stderr}")
            time.sleep(0.05)

        if not started_flag.exists():
            proc.kill()
            raise HTTPException(status_code=504, detail="Timed out waiting for step_2 before SIGKILL")

        killed_pid = proc.pid
        os.kill(killed_pid, signal.SIGKILL)
        proc.wait(timeout=5.0)
        return {
            "run_id": run_id,
            "killed_pid": killed_pid,
            "message": f"Process PID {killed_pid} killed with SIGKILL at step_2. Click Resume to recover seamlessly.",
        }

    return app
