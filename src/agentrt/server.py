"""Local FastAPI server powering the AgentRT desktop visual console."""

from __future__ import annotations

import asyncio
import json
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
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__
from .engine import DurableEngine
from .harnesses import (
    add_custom_agent,
    default_custom_agents_path,
    delete_custom_agent,
    discover_harnesses,
    fetch_agy_models,
    inspect_agent_file,
    load_custom_agents,
)
from .providers import (
    default_config_path,
    discover_ollama_models,
    load_provider_config,
    merge_default_models,
    save_provider_config,
)
from .schema import ModelEndpointSpec, WorkflowSpec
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
            "title": "多 Agent 同时干活再汇总",
            "description": "同时派出 3 个小助手分别检查架构、安全和性能，最后自动合成一份总结。",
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
            "title": "重要操作先问我确认",
            "description": "先写好草稿，到关键发布步骤会自动暂停并弹窗等你点「同意」或「拒绝」。",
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
            "title": "出错后自动恢复原状",
            "description": "前两步先写文件，第 3 步故意出错，演示自动把前面改过的文件全部撤销还原。",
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
        {
            "id": "agent_loop",
            "title": "自主多步助手（会自己调工具）",
            "description": "让模型自己决定读/写文件并在完成后汇报（需先在「模型设置」里选好本地 Ollama 或云端模型）。",
            "yaml": yaml.safe_dump(
                {
                    "name": "durable-agent-loop-demo",
                    "entry": "coder_agent",
                    "rollback_on_failure": True,
                    "sandbox": {
                        "workspace_root": ws,
                        "allowed_commands": ["python3"],
                        "default_timeout_sec": 15,
                    },
                    "nodes": {
                        "coder_agent": {
                            "type": "agent",
                            "tier": "auto",
                            "max_turns": 4,
                            "allowed_tools": ["fs_read", "fs_write", "fs_delete"],
                            "high_risk_tools": ["fs_delete"],
                            "prompt": "Write a file agent/hello.txt with content 'Hello from AgentRT', then return final answer.",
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


class ForkRunRequest(BaseModel):
    from_node_id: str
    new_run_id: str | None = None
    node_overrides: dict[str, dict[str, Any]] | None = None
    context_overrides: dict[str, Any] | None = None
    resume: bool = True


class ProviderConfigRequest(BaseModel):
    models: dict[str, dict[str, Any]] = Field(default_factory=dict)


class CustomAgentRequest(BaseModel):
    name: str | None = None
    harness: str
    model: str | None = None
    path: str | None = None
    description: str | None = None
    prompt_body: str | None = None


class InspectFileRequest(BaseModel):
    path: str


def _notify_macos_hitl(run_id: str, summary: str) -> None:
    """Fire a non-blocking native macOS notification when a run pauses for HITL approval."""
    if sys.platform != "darwin" or os.environ.get("PYTEST_CURRENT_TEST"):
        return
    title = "AgentRT 需要人工审批"
    body = f"{run_id}: {summary[:110]}".replace('"', '\\"')
    script = f'display notification "{body}" with title "{title}"'
    try:
        subprocess.Popen(
            ["osascript", "-e", script],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        pass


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

    # Warm Antigravity (agy) model list cache in background on desktop startup
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        _spawn_background(fetch_agy_models)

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

    def _run_in_background(run_id: str) -> None:
        def _worker() -> None:
            try:
                res = engine.resume(run_id)
                if res.status == "waiting_approval" and res.pending_approval:
                    _notify_macos_hitl(run_id, res.pending_approval["action_summary"])
            except (RunLockedError, Exception):
                pass

        _spawn_background(_worker)

    @app.get("/api/providers")
    def get_providers() -> dict[str, Any]:
        cfg = load_provider_config()
        return {"config_path": str(default_config_path()), "models": cfg.get("models", {})}

    @app.put("/api/providers")
    def update_providers(req: ProviderConfigRequest) -> dict[str, Any]:
        cleaned: dict[str, Any] = {}
        for tier in ("local", "cloud"):
            raw = req.models.get(tier)
            if raw and raw.get("base_url") and raw.get("model"):
                spec = ModelEndpointSpec.model_validate(raw)
                cleaned[tier] = spec.model_dump(mode="json", exclude_none=True)
        path = save_provider_config({"models": cleaned})
        return {"config_path": str(path), "models": cleaned}

    @app.get("/api/providers/ollama")
    def scan_ollama(base_url: str = "http://127.0.0.1:11434") -> dict[str, Any]:
        models = discover_ollama_models(base_url=base_url)
        return {"base_url": base_url, "models": models, "online": len(models) > 0}

    @app.get("/api/harnesses")
    def list_harnesses(project_dir: str | None = None) -> dict[str, Any]:
        proj = Path(project_dir).expanduser().resolve() if project_dir else workspace_root
        return discover_harnesses(project_dir=proj)

    @app.get("/api/harnesses/{harness_id}/models")
    def list_harness_models(harness_id: str, refresh: bool = False) -> dict[str, Any]:
        if harness_id == "antigravity":
            options = fetch_agy_models(force_refresh=refresh)
            return {"harness": harness_id, "model_options": options}
        report = discover_harnesses(project_dir=workspace_root)
        entry = next((h for h in report["harnesses"] if h["id"] == harness_id), None)
        if entry is None:
            raise HTTPException(status_code=404, detail=f"Unknown harness '{harness_id}'")
        return {"harness": harness_id, "model_options": entry.get("model_options", [])}

    @app.get("/api/agents/custom")
    def get_custom_agents() -> dict[str, Any]:
        return {
            "config_path": str(default_custom_agents_path()),
            "agents": load_custom_agents(),
        }

    @app.post("/api/agents/inspect-file")
    def inspect_existing_agent_file(req: InspectFileRequest) -> dict[str, Any]:
        try:
            return inspect_agent_file(req.path)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/agents/custom")
    def create_custom_agent(req: CustomAgentRequest) -> dict[str, Any]:
        try:
            saved = add_custom_agent(req.model_dump(exclude_none=True))
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"agent": saved}

    @app.delete("/api/agents/custom/{agent_id}")
    def remove_custom_agent(agent_id: str) -> dict[str, Any]:
        if not delete_custom_agent(agent_id):
            raise HTTPException(status_code=404, detail=f"Custom agent '{agent_id}' not found")
        return {"deleted": True, "id": agent_id}

    @app.post("/api/system/pick-agent-file")
    def pick_agent_file() -> dict[str, Any]:
        """Open native macOS Finder file chooser to pick an existing .md agent file."""
        if sys.platform != "darwin" or os.environ.get("PYTEST_CURRENT_TEST"):
            raise HTTPException(status_code=400, detail="Native file chooser is only available on macOS")
        script = (
            'POSIX path of (choose file with prompt "选择电脑上已有的 Agent 定义文件 (.md)" '
            'of type {"public.text", "net.daringfireball.markdown", "md"})'
        )
        proc = subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
        if proc.returncode != 0:
            return {"cancelled": True}
        chosen = proc.stdout.strip()
        if not chosen:
            return {"cancelled": True}
        try:
            return {"cancelled": False, "file": inspect_agent_file(chosen)}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/runs/{run_id}/events")
    async def stream_run_events(run_id: str, once: bool = False) -> StreamingResponse:
        if store.get_run(run_id) is None:
            raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found")

        async def _event_gen():
            last_sig = None
            terminal = {"succeeded", "failed", "rolled_back"}
            while True:
                summary = store.get_run_summary(run_id)
                if summary is None:
                    break
                run_row = summary["run"]
                sig = (
                    run_row["status"],
                    run_row["updated_at"],
                    len(summary["attempts"]),
                    len(summary["approvals"]),
                )
                if sig != last_sig:
                    last_sig = sig
                    payload = json.dumps(summary, ensure_ascii=False)
                    yield f"event: snapshot\ndata: {payload}\n\n"
                if once or run_row["status"] in terminal:
                    yield f"event: done\ndata: {json.dumps({'status': run_row['status']})}\n\n"
                    break
                await asyncio.sleep(0.3)

        return StreamingResponse(
            _event_gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/runs")
    def start_run(req: StartRunRequest) -> dict[str, Any]:
        try:
            raw = yaml.safe_load(req.workflow_yaml)
            if not isinstance(raw, dict):
                raise ValueError("Workflow YAML must be a mapping")
            wf = merge_default_models(WorkflowSpec.model_validate(raw))
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid workflow YAML: {exc}") from exc

        run_id = req.run_id or f"run_{uuid.uuid4().hex[:10]}"
        ctx = dict(req.context)
        ctx.setdefault("steps", {})
        try:
            store.create_run(run_id, wf.model_dump(mode="json"), initial_context=ctx)
        except Exception as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        _run_in_background(run_id)
        return {"run_id": run_id, "status": "running"}

    @app.post("/api/runs/{run_id}/fork")
    def fork_run_api(run_id: str, req: ForkRunRequest) -> dict[str, Any]:
        try:
            res = engine.fork(
                run_id,
                req.from_node_id,
                new_run_id=req.new_run_id,
                node_overrides=req.node_overrides,
                context_overrides=req.context_overrides,
                auto_resume=False,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        if req.resume:
            _run_in_background(res.run_id)
        return {"run_id": res.run_id, "status": "running" if req.resume else res.status}

    @app.post("/api/runs/{run_id}/resume")
    def resume_run(run_id: str) -> dict[str, Any]:
        if store.get_run(run_id) is None:
            raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found")

        # Unblock any SIGKILL demo hold flag if present
        demo_flag = workspace_root / f"sigkill_{run_id}" / "block.flag"
        if demo_flag.exists():
            demo_flag.unlink(missing_ok=True)

        _run_in_background(run_id)
        return {"run_id": run_id, "status": "resuming"}

    @app.post("/api/runs/{run_id}/approve")
    def approve_run(run_id: str, req: DecisionRequest) -> dict[str, Any]:
        try:
            approval = store.decide_pending_approval(run_id, "approved", comment=req.comment)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if req.resume:
            _run_in_background(run_id)
        return {"run_id": run_id, "approval": approval, "resumed": req.resume}

    @app.post("/api/runs/{run_id}/reject")
    def reject_run(run_id: str, req: DecisionRequest) -> dict[str, Any]:
        try:
            approval = store.decide_pending_approval(run_id, "rejected", comment=req.comment)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if req.resume:
            _run_in_background(run_id)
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
