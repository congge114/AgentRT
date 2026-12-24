"""Tests for rule-based model routing, OpenAI-compatible client, and cloud escalation."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from agentrt.engine import DurableEngine
from agentrt.schema import WorkflowSpec
from agentrt.store import SQLiteStore


class _MockOpenAIServer:
    """Tiny local OpenAI-compatible HTTP server for deterministic tests."""

    def __init__(self, handler_fn) -> None:
        self.calls: list[dict[str, Any]] = []
        calls_ref = self.calls

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                calls_ref.append(body)
                status, resp = handler_fn(body, len(calls_ref))
                encoded = json.dumps(resp).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, format: str, *args: Any) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.base_url = f"http://127.0.0.1:{self._server.server_port}/v1"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> "_MockOpenAIServer":
        self._thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self._server.shutdown()
        self._server.server_close()


def test_local_vs_cloud_routing_and_retry_escalation(tmp_path: Path) -> None:
    """Simple task -> local, complex task -> cloud, invalid local JSON -> auto-escalates to cloud."""

    def local_handler(body: dict[str, Any], call_idx: int):
        prompt = body["messages"][-1]["content"]
        if "EXTRACT_STRICT" in prompt:
            # Return malformed JSON to force schema validation failure and escalation
            content = "not valid json at all"
        else:
            content = json.dumps({"summary": "local-ok"})
        return 200, {
            "id": f"local-{call_idx}",
            "model": "qwen2.5:7b",
            "choices": [{"message": {"role": "assistant", "content": content}}],
        }

    def cloud_handler(body: dict[str, Any], call_idx: int):
        prompt = body["messages"][-1]["content"]
        if "EXTRACT_STRICT" in prompt:
            content = json.dumps({"risk": "low", "score": 95})
        else:
            content = json.dumps({"plan": "deep-cloud-plan"})
        return 200, {
            "id": f"cloud-{call_idx}",
            "model": "cloud-pro-model",
            "choices": [{"message": {"role": "assistant", "content": content}}],
        }

    with _MockOpenAIServer(local_handler) as local_srv, _MockOpenAIServer(cloud_handler) as cloud_srv:
        wf = WorkflowSpec.model_validate(
            {
                "name": "routing-demo",
                "entry": "simple_node",
                "models": {
                    "local": {"base_url": local_srv.base_url, "model": "qwen2.5:7b"},
                    "cloud": {"base_url": cloud_srv.base_url, "model": "cloud-pro-model"},
                },
                "routing": {"local_max_chars": 200},
                "sandbox": {"workspace_root": str(tmp_path)},
                "nodes": {
                    "simple_node": {
                        "type": "llm",
                        "prompt": "Summarize this short note.",
                        "expect_json": True,
                        "edges": [{"to": "complex_node"}],
                    },
                    "complex_node": {
                        "type": "llm",
                        "complexity": "high",
                        "prompt": "Design architecture.",
                        "expect_json": True,
                        "edges": [{"to": "escalating_node"}],
                    },
                    "escalating_node": {
                        "type": "llm",
                        "prompt": "EXTRACT_STRICT fields from {{ steps.simple_node.summary }}",
                        "retry": {"max_attempts": 2},
                        "escalate_to_cloud_on_retry": True,
                        "output_schema": {
                            "type": "object",
                            "required": ["risk", "score"],
                            "properties": {
                                "risk": {"type": "string"},
                                "score": {"type": "integer"},
                            },
                        },
                    },
                },
            }
        )

        store = SQLiteStore(tmp_path / "router.db")
        res = DurableEngine(store).start(wf, run_id="run_route_01")

        assert res.status == "succeeded", res.error
        assert res.context["steps"]["simple_node"] == {"summary": "local-ok"}
        assert res.context["steps"]["complex_node"] == {"plan": "deep-cloud-plan"}
        assert res.context["steps"]["escalating_node"] == {"risk": "low", "score": 95}

        # Verify routing audit trail in SQLite
        simple_att = store.list_attempts("run_route_01", node_id="simple_node")
        assert simple_att[0]["model_tier"] == "local"

        complex_att = store.list_attempts("run_route_01", node_id="complex_node")
        assert complex_att[0]["model_tier"] == "cloud"

        esc_att = store.list_attempts("run_route_01", node_id="escalating_node")
        assert [(a["attempt_no"], a["model_tier"], a["status"]) for a in esc_att] == [
            (1, "local", "failed"),
            (2, "cloud", "succeeded"),
        ]


def test_node_explicit_model_override_in_select_route() -> None:
    from agentrt.router import select_route

    wf = WorkflowSpec.model_validate(
        {
            "name": "override-demo",
            "entry": "n1",
            "models": {
                "local": {"base_url": "http://127.0.0.1:11434/v1", "model": "qwen2.5:7b"},
            },
            "nodes": {
                "n1": {
                    "type": "llm",
                    "tier": "local",
                    "model": "qwen2.5:14b",
                    "prompt": "hi",
                }
            },
        }
    )
    decision = select_route(wf.nodes["n1"], "hi", wf)
    assert decision.tier == "local"
    assert decision.endpoint.model == "qwen2.5:14b"
