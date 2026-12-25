"""Local FastAPI server powering the AgentRT desktop visual console."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Literal

import yaml
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__
from .engine import DurableEngine
from .worktree import apply_worktree_changes, find_git_root, inspect_worktree_diff, remove_worktree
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
    validate_base_url,
)
from .sandbox import _atomic_write_text, redact_secrets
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


class FollowupRequest(BaseModel):
    prompt: str
    mode: Literal["same", "auto_team", "single"] = "same"
    workspace_root: str | None = None


class DecisionRequest(BaseModel):
    edited_plan: dict[str, Any] | None = None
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
    body = f"{run_id}: {summary[:110]}".replace("\0", "")
    try:
        subprocess.Popen(
            ["osascript", "-e", "on run argv", "-e",
             "display notification (item 1 of argv) with title (item 2 of argv)",
             "-e", "end run", "--", body, title],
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


_settings_lock = threading.Lock()


def ui_state(**changes: Any) -> dict[str, Any]:
    path = Path(os.environ.get("AGENTRT_UI_STATE") or "~/.agentrt/ui_state.json").expanduser()
    with _settings_lock:
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            state = {}
        if not isinstance(state, dict) or not isinstance(state.get("last_workspace", ""), str):
            state = {}
        if changes:
            state.update(changes)
            _atomic_write_text(path, json.dumps(state, ensure_ascii=False))
        return state


class UIPreferences(BaseModel):
    last_workspace: str


def _load_team_presets(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or []
        json.dumps(data, allow_nan=False)
    except (OSError, ValueError, TypeError, RecursionError, yaml.YAMLError) as exc:
        raise HTTPException(status_code=400, detail="Invalid team presets file") from exc
    if not isinstance(data, list) or not all(isinstance(item, dict) and isinstance(item.get("id"), str) for item in data):
        raise HTTPException(status_code=400, detail="Invalid team presets file")
    return data


def create_app(db_path: str | Path) -> FastAPI:
    db_file = Path(db_path).expanduser().resolve()
    store = SQLiteStore(db_file)
    log_lock = threading.Lock()
    worktree_lock = threading.Lock()
    logs: dict[str, deque[dict[str, Any]]] = {}
    preset_path = Path(os.environ.get("AGENTRT_TEAM_PRESETS") or "~/.agentrt/team_presets.yaml").expanduser()

    def on_log(run_id: str, node_id: str, chunk: str) -> None:
        limit = 24 * 1024
        text = redact_secrets(chunk).encode()[-limit:].decode(errors="ignore")
        with log_lock:
            if run_id not in logs and len(logs) >= 50:
                active = set(engine.active_run_ids(db_file))
                oldest = next((rid for rid in logs if rid not in active), next(iter(logs)))
                del logs[oldest]
            entries = logs.setdefault(run_id, deque(maxlen=160))
            seq = entries[-1]["seq"] + 1 if entries else 1
            entries.append({"seq": seq, "node_id": node_id, "text": text})
            size = sum(len(item["text"].encode()) for item in entries)
            while size > limit:
                size -= len(entries.popleft()["text"].encode())

    engine = DurableEngine(store, on_log=on_log)
    ui_dir = _resolve_ui_dir()
    workspace_root = _default_workspace(db_file)

    app = FastAPI(title="AgentRT Desktop Console", version=__version__)
    app.state.engine = engine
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

    @app.get("/api/team-presets")
    def team_presets() -> dict[str, Any]:
        with _settings_lock:
            return {"presets": _load_team_presets(preset_path)}

    @app.post("/api/team-presets")
    def save_team_preset(req: dict[str, Any]) -> dict[str, Any]:
        name = req.get("name") or req.get("title")
        if not isinstance(name, str) or not name.strip():
            raise HTTPException(status_code=400, detail="Preset name required")
        preset_id = req.get("id") or f"team_{uuid.uuid4().hex[:12]}"
        if not isinstance(preset_id, str) or "/" in preset_id or not preset_id.strip():
            raise HTTPException(status_code=400, detail="Invalid preset id")
        preset = {**req, "id": preset_id, "name": name.strip()}
        with _settings_lock:
            items = [p for p in _load_team_presets(preset_path) if p["id"] != preset_id]
            items.append(preset)
            _atomic_write_text(preset_path, yaml.safe_dump(items, allow_unicode=True, sort_keys=False))
        return {"preset": preset}

    @app.delete("/api/team-presets/{preset_id}")
    def remove_team_preset(preset_id: str) -> dict[str, Any]:
        with _settings_lock:
            items = _load_team_presets(preset_path)
            remaining = [p for p in items if p["id"] != preset_id]
            if len(items) == len(remaining):
                raise HTTPException(status_code=404, detail="Preset not found")
            _atomic_write_text(preset_path, yaml.safe_dump(remaining, allow_unicode=True, sort_keys=False))
        return {"deleted": True, "id": preset_id}

    @app.get("/api/ui-prefs")
    def get_ui_prefs() -> dict[str, Any]:
        return {"last_workspace": ui_state().get("last_workspace", "")}

    @app.put("/api/ui-prefs")
    def save_ui_prefs(req: UIPreferences) -> dict[str, Any]:
        ui_state(last_workspace=req.last_workspace)
        return req.model_dump()

    @app.get("/api/runs")
    def list_runs(
        limit: int = 40, offset: int = 0, q: str | None = None, status: str | None = None,
    ) -> dict[str, Any]:
        items, total = store.list_runs_summary(limit=limit, offset=offset, q=q, status=status)
        return {"runs": items, "total": total}

    @app.delete("/api/runs/{run_id}")
    def delete_run(run_id: str) -> dict[str, Any]:
        try:
            if run_id in engine.active_run_ids(db_file):
                raise RunLockedError(f"Run '{run_id}' is active")
            with worktree_lock:
                run = store.get_run(run_id)
                if run and not run["owner_pid"]:
                    engine.discard_ready_worktrees(run_id)
                if not store.delete_run(run_id):
                    raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found")
        except RunLockedError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        with log_lock:
            logs.pop(run_id, None)
        return {"deleted": True, "id": run_id}

    @app.post("/api/runs/{run_id}/cancel")
    def cancel_run(run_id: str) -> dict[str, Any]:
        try:
            return engine.cancel(run_id)
        except RunLockedError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/runs/{run_id}/retry-workers")
    def retry_workers(run_id: str) -> dict[str, Any]:
        try:
            engine.validate_worker_retry(run_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (RunLockedError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        _run_in_background(run_id, retry_workers=True)
        return {"run_id": run_id, "status": "running"}

    @app.get("/api/runs/{run_id}")
    def get_run(run_id: str) -> dict[str, Any]:
        summary = store.get_run_summary(run_id)
        if summary is None:
            raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found")
        with log_lock:
            summary["live_logs"] = list(logs.get(run_id, ()))
        return summary

    def _run_in_background(run_id: str, *, retry_workers: bool = False) -> None:
        def _failed() -> None:
            logging.getLogger(__name__).exception("Background execution failed for run %s", run_id)
            store.stop_run(run_id, failed=True)

        def _worker() -> None:
            try:
                res = engine.retry_failed_workers(run_id) if retry_workers else engine.resume(run_id)
            except RunLockedError:
                return
            except Exception:
                _failed()
                return
            try:
                if res.status == "waiting_approval" and res.pending_approval:
                    _notify_macos_hitl(run_id, res.pending_approval["action_summary"])
            except Exception:
                logging.getLogger(__name__).exception("Approval notification failed for run %s", run_id)

        try:
            _spawn_background(_worker)
        except Exception as exc:
            _failed()
            raise HTTPException(status_code=503, detail="Cannot start background worker") from exc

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
                try:
                    spec = ModelEndpointSpec.model_validate(raw)
                    validate_base_url(spec.base_url)
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=f"Invalid {tier} endpoint") from exc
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

    @app.get("/api/system/git-info")
    def git_info(path: str) -> dict[str, Any]:
        root = find_git_root(Path(path).expanduser())
        branch = None
        if root:
            branch = subprocess.run(
                ["git", "branch", "--show-current"], cwd=root, text=True, capture_output=True, timeout=5,
            ).stdout.strip() or None
        return {"is_git_repo": root is not None, "repo_root": str(root) if root else None, "branch": branch}

    @app.post("/api/system/pick-folder")
    def pick_folder() -> dict[str, Any]:
        if sys.platform != "darwin":
            raise HTTPException(status_code=400, detail="Native folder chooser is only available on macOS")
        try:
            proc = subprocess.run(
                ["osascript", "-e", 'POSIX path of (choose folder with prompt "选择工作目录")'],
                capture_output=True, text=True, timeout=120,
            )
        except subprocess.TimeoutExpired:
            return {"cancelled": True}
        chosen = proc.stdout.rstrip("\r\n") if proc.returncode == 0 else ""
        return {"cancelled": not chosen, "path": chosen}

    @app.post("/api/system/pick-agent-file")
    def pick_agent_file() -> dict[str, Any]:
        """Open native macOS Finder file chooser to pick an existing .md agent file."""
        if sys.platform != "darwin" or os.environ.get("PYTEST_CURRENT_TEST"):
            raise HTTPException(status_code=400, detail="Native file chooser is only available on macOS")
        script = (
            'POSIX path of (choose file with prompt "选择电脑上已有的 Agent 定义文件 (.md)" '
            'of type {"public.text", "net.daringfireball.markdown", "md"})'
        )
        try:
            proc = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=120)
        except subprocess.TimeoutExpired:
            return {"cancelled": True}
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
            terminal = {"succeeded", "failed", "rolled_back", "cancelled"}
            while True:
                run_row = store.get_run(run_id)
                if run_row is None:
                    yield "event: deleted\ndata: {}\n\n"
                    break
                with log_lock:
                    live_logs = list(logs.get(run_id, ()))
                seq = live_logs[-1]["seq"] if live_logs else 0
                sig = (run_row["rev"], run_row["status"], seq)
                if sig != last_sig:
                    last_sig = sig
                    summary = store.get_run_summary(run_id)
                    if summary is None:
                        yield "event: deleted\ndata: {}\n\n"
                        break
                    summary["live_logs"] = live_logs
                    payload = json.dumps(summary, ensure_ascii=False)
                    yield f"event: snapshot\ndata: {payload}\n\n"
                if once or run_row["status"] in terminal:
                    yield f"event: done\ndata: {json.dumps({'status': run_row['status']})}\n\n"
                    break
                await asyncio.sleep(0.15)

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
        ctx.pop("_worktrees", None)
        ctx.setdefault("steps", {})
        try:
            store.create_run(run_id, wf.model_dump(mode="json"), initial_context=ctx)
        except Exception as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        _run_in_background(run_id)
        return {"run_id": run_id, "status": "running"}

    @app.post("/api/runs/{run_id}/followup")
    def followup(run_id: str, req: FollowupRequest) -> dict[str, Any]:
        try:
            new_id = engine.create_followup_run(
                run_id, req.prompt, mode=req.mode, workspace_root=req.workspace_root,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        _run_in_background(new_id)
        return {"run_id": new_id, "parent_run_id": run_id, "status": "running"}

    def _diff_run(run_id: str) -> dict[str, Any]:
        run = store.get_run(run_id)
        if not run:
            raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found")
        return run

    @app.get("/api/runs/{run_id}/diffs")
    def run_diffs(run_id: str) -> dict[str, Any]:
        run = _diff_run(run_id)
        trees = run["context"].get("_worktrees", {})
        diffs = []
        for worker_id, info in trees.items():
            item = {**info, "is_worktree": True, "files": [], "total_additions": 0,
                    "total_deletions": 0, "truncated": False}
            if info["status"] == "ready":
                try:
                    _, path = engine.worktree_paths(run_id, worker_id, info)
                    if find_git_root(path) != path:
                        raise RuntimeError("Worktree unavailable")
                    item.update(inspect_worktree_diff(path, info["base_commit"], worker_id=worker_id))
                except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
                    item["error"] = str(exc)
            diffs.append(item)
        if not trees:
            workspace = run["workflow_snapshot"].get("sandbox", {}).get("workspace_root", ".")
            root = find_git_root(Path(workspace).expanduser())
            if root:
                diffs.append({**inspect_worktree_diff(root), "is_worktree": False, "status": "ready"})
        return {"run_id": run_id, "diffs": diffs}

    def _finish_worktree(run_id: str, worker_id: str, status: str) -> dict[str, Any]:
        with worktree_lock:
            run = _diff_run(run_id)
            trees = run["context"].get("_worktrees", {})
            info = trees.get(worker_id)
            if not info:
                raise HTTPException(status_code=404, detail="Worker worktree not found")
            if info["status"] != "ready" or run["owner_pid"] or run_id in engine.active_run_ids(db_file):
                raise HTTPException(status_code=409, detail="Worktree is busy or already resolved")
            try:
                repo, path = engine.worktree_paths(run_id, worker_id, info)
                if status == "applied":
                    result = apply_worktree_changes(repo, path, info["base_commit"])
                else:
                    if not remove_worktree(repo, path):
                        raise RuntimeError("Could not discard worktree")
                    result = {"removed_worktree": True}
            except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            info["status"] = status
            store.update_run_context(run_id, {"_worktrees": trees})
            return {"run_id": run_id, "worker_id": worker_id, "status": status, **result}

    @app.post("/api/runs/{run_id}/diffs/{worker_id}/apply")
    def apply_diff(run_id: str, worker_id: str) -> dict[str, Any]:
        return _finish_worktree(run_id, worker_id, "applied")

    @app.post("/api/runs/{run_id}/diffs/{worker_id}/discard")
    def discard_diff(run_id: str, worker_id: str) -> dict[str, Any]:
        return _finish_worktree(run_id, worker_id, "discarded")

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
        if run_id in engine.active_run_ids(db_file):
            raise HTTPException(status_code=409, detail=f"Run '{run_id}' is already running")

        # Unblock any SIGKILL demo hold flag if present
        demo_flag = workspace_root / f"sigkill_{run_id}" / "block.flag"
        if demo_flag.exists():
            demo_flag.unlink(missing_ok=True)

        _run_in_background(run_id)
        return {"run_id": run_id, "status": "resuming"}

    @app.post("/api/runs/{run_id}/approve")
    def approve_run(run_id: str, req: DecisionRequest) -> dict[str, Any]:
        try:
            approval = engine.approve_with_edits(run_id, comment=req.comment, edited_plan=req.edited_plan)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if req.resume:
            _run_in_background(run_id)
        return {"run_id": run_id, "approval": approval, "resumed": req.resume}

    @app.post("/api/runs/{run_id}/reject")
    def reject_run(run_id: str, req: DecisionRequest) -> dict[str, Any]:
        try:
            with worktree_lock:
                approval = store.decide_pending_approval(run_id, "rejected", comment=req.comment)
                engine.discard_ready_worktrees(run_id)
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
            "pathlib.Path('step1_runs.log').open('a', encoding='utf-8').write('ran\\n'); "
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
