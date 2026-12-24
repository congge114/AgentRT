import json
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from types import SimpleNamespace

from agentrt.engine import DurableEngine, ToolSandbox
from agentrt.schema import WorkflowSpec
from agentrt.store import AttemptStart, SQLiteStore


def parallel_workflow(tmp_path, branches):
    return WorkflowSpec(
        name="parallel", entry="group", sandbox={"workspace_root": str(tmp_path)},
        nodes={
            **branches,
            "group": {"type": "parallel", "branches": list(branches), "edges": [{"to": "join"}]},
            "join": {
                "type": "router",
                "set_context": {"joined": ["{{ steps." + b + " }}" for b in branches]},
            },
        },
    )


def test_parallel_fanout_fanin_and_concurrency(tmp_path, monkeypatch):
    def sleeping_tool(self, tool, args, **kwargs):
        time.sleep(0.2)
        return SimpleNamespace(output=args["path"], rollback_meta=None)

    monkeypatch.setattr(ToolSandbox, "execute", sleeping_tool)
    workflow = parallel_workflow(tmp_path, {
        b: {"type": "tool", "tool": "fs_read", "args": {"path": b}} for b in "abc"
    })
    engine = DurableEngine(SQLiteStore(tmp_path / "runs.db"))
    started = time.monotonic()
    result = engine.start(workflow)
    assert time.monotonic() - started < 0.6
    assert result.status == "succeeded"
    assert result.context["joined"] == list("abc")
    assert result.context["steps"]["group"] == {b: b for b in "abc"}


def test_parallel_crash_recovery_skips_completed_branches(tmp_path, monkeypatch):
    calls = []

    def counted_tool(self, tool, args, **kwargs):
        calls.append(args["path"])
        return SimpleNamespace(output=args["path"], rollback_meta=None)

    monkeypatch.setattr(ToolSandbox, "execute", counted_tool)
    workflow = parallel_workflow(tmp_path, {
        b: {"type": "tool", "tool": "fs_read", "args": {"path": b}} for b in "ab"
    })
    store = SQLiteStore(tmp_path / "runs.db")
    store.create_run("resume", workflow.model_dump(mode="json"))
    first = store.start_attempt(AttemptStart("resume", "a", "execute", 1))
    store.complete_branch_attempt(first, counted_tool(None, "fs_read", {"path": "a"}).output)
    store.start_attempt(AttemptStart("resume", "b", "execute", 1))
    result = DurableEngine(store).resume("resume")
    assert result.status == "succeeded"
    assert calls == ["a", "b"]
    assert result.context["joined"] == calls
    assert [a["status"] for a in store.list_attempts("resume", "b")] == ["interrupted", "succeeded"]


def test_parallel_branch_failure_triggers_saga_rollback(tmp_path):
    workflow = parallel_workflow(tmp_path, {
        "a": {"type": "tool", "tool": "fs_write", "args": {"path": "out.txt", "content": "ok"}},
        "b": {"type": "tool", "tool": "fs_read", "args": {"path": "missing"}, "retry": {"max_attempts": 2}},
    })
    store = SQLiteStore(tmp_path / "runs.db")
    result = DurableEngine(store).start(workflow)
    assert result.status == "rolled_back"
    assert store.list_attempts(result.run_id, "a", "execute")[0]["status"] == "succeeded"
    assert store.list_attempts(result.run_id, "a", "compensate")[0]["status"] == "succeeded"
    failed = store.list_attempts(result.run_id, "b")
    assert len(failed) == 2
    assert all(a["status"] == "failed" and a["duration_ms"] >= 0 for a in failed)
    assert not (tmp_path / "out.txt").exists()


def test_metrics_duration_and_token_usage_summary(tmp_path):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            time.sleep(0.02)
            body = json.dumps({
                "model": "mock",
                "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    store = SQLiteStore(tmp_path / "runs.db")
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            workflow = WorkflowSpec(
                name="metrics", entry="ask",
                models={"local": {"base_url": f"http://127.0.0.1:{server.server_port}/v1", "model": "mock"}},
                nodes={"ask": {"type": "llm", "tier": "local", "prompt": "hello"}},
            )
            result = DurableEngine(store).start(workflow)
        finally:
            server.shutdown()
            worker.join()
    assert result.status == "succeeded"
    summary = store.get_run_summary(result.run_id)
    duration = summary["attempts"][0]["duration_ms"]
    assert isinstance(duration, int) and duration >= 20
    assert summary["metrics"] == {
        "total_duration_ms": duration, "total_prompt_tokens": 12,
        "total_completion_tokens": 8, "total_tokens": 20, "tier_counts": {"local": 1},
    }
