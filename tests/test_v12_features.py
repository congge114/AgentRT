"""Integration coverage for AgentRT 1.2 backend workflows."""

import subprocess
from pathlib import Path
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from agentrt import engine as runtime
from agentrt import server
from agentrt.schema import WorkflowSpec
from agentrt.worktree import (
    apply_worktree_changes, ensure_worker_worktree, find_git_root, inspect_worktree_diff,
)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()

    def git(*args):
        subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)

    git("init", "-q")
    assert find_git_root(root) is None
    (root / "shared.txt").write_text("original\n")
    (root / "delete.txt").write_text("obsolete\n")
    git("add", ".")
    git("-c", "user.email=test@example.org", "-c", "user.name=Test", "commit", "-qm", "base")
    return root.resolve()


@pytest.fixture
def api(monkeypatch, tmp_path):
    # Run the same background callback inline so responses can be checked without polling.
    monkeypatch.setattr(server, "_spawn_background", lambda fn, *args: fn(*args))
    monkeypatch.setattr(server, "_notify_macos_hitl", lambda *args: None)
    app = server.create_app(tmp_path / "runs.db")
    with TestClient(app) as client:
        yield client, app.state.engine


def workflow(root, node, **options):
    return WorkflowSpec.model_validate({
        "name": "test", "entry": "main", "sandbox": {"workspace_root": str(root)},
        "nodes": {"main": node}, **options,
    })


def team(**options):
    return {"type": "auto_team", "prompt": "Build feature", "team_workers": [{"tier": "local"}], **options}


def mock_team(monkeypatch, worker, tasks=("one", "two")):
    def invoke(spec, prompt, node, workflow, sandbox, **hooks):
        if prompt.startswith("Plan "):
            output = {"strategy": "split", "subtasks": [{"prompt": t} for t in tasks]}
        elif prompt.startswith("Synthesize "):
            output = "Feature built"
        else:
            output = worker(prompt, sandbox.workspace_root)
        return output, "local", "test", {"total_tokens": 3}

    monkeypatch.setattr(runtime.DurableEngine, "_invoke_team_member", staticmethod(invoke))


def test_isolated_team_diffs_apply_discard_and_conflicts(api, repo, monkeypatch):
    client, engine = api
    barrier = Barrier(2)

    def edit(prompt, root):
        (root / "shared.txt").write_text(prompt + "\n")
        (root / "delete.txt").unlink()
        (root / "new file.txt").write_text("new\n")
        barrier.wait(timeout=10)
        assert (root / "shared.txt").read_text() == prompt + "\n"
        return prompt

    mock_team(monkeypatch, edit)
    info = client.get("/api/system/git-info", params={"path": str(repo)}).json()
    assert info["is_git_repo"] and info["branch"] and info["repo_root"] == str(repo)
    run = engine.start(workflow(repo, team(isolate_worktrees=True)))
    assert run.status == "succeeded", run.error
    url = f"/api/runs/{run.run_id}/diffs"
    diffs = {d["worker_id"]: d for d in client.get(url).json()["diffs"]}
    assert set(diffs) == {"sub_1", "sub_2"}
    for worker, expected in (("sub_1", "+one"), ("sub_2", "+two")):
        diff = diffs[worker]
        assert diff["is_worktree"] and diff["total_additions"] == diff["total_deletions"] == 2
        assert {f["status"] for f in diff["files"]} == {"A", "M", "D"}
        assert any(expected in f["diff"] for f in diff["files"])
    assert client.post(url + "/sub_2/discard").status_code == 200
    assert not Path(diffs["sub_2"]["worktree_path"]).exists()
    assert (repo / "shared.txt").read_text() == "original\n"
    (repo / "shared.txt").write_text("conflict\n")
    assert client.post(url + "/sub_1/apply").status_code == 409
    assert not (repo / "new file.txt").exists()
    (repo / "shared.txt").write_text("original\n")
    applied = client.post(url + "/sub_1/apply")
    assert applied.status_code == 200, applied.text
    assert not Path(diffs["sub_1"]["worktree_path"]).exists()
    assert (repo / "shared.txt").read_text() == "one\n"
    assert (repo / "new file.txt").read_text() == "new\n"
    assert not (repo / "delete.txt").exists()
    assert client.post(url + "/sub_1/discard").status_code == 409
    assert {d["status"] for d in client.get(url).json()["diffs"]} == {"applied", "discarded"}


def test_safe_untracked_preview_and_apply(repo, tmp_path):
    base = tmp_path / "trees"
    wt = ensure_worker_worktree(repo, base, "../../evil")
    assert wt.worktree_path.parent == base.resolve()
    assert ensure_worker_worktree(repo, base, "../../evil") == wt
    (wt.worktree_path / "file").write_text("hello\n" * 200)
    (wt.worktree_path / "binary").write_bytes(b"\0binary")
    (wt.worktree_path / "link").symlink_to(tmp_path)
    diff = inspect_worktree_diff(wt.worktree_path, max_bytes=64)
    assert diff["truncated"] and [item["path"] for item in diff["files"]] == ["file"]
    assert len(diff["files"][0]["diff"].encode()) <= 64
    with pytest.raises((ValueError, RuntimeError)):
        apply_worktree_changes(repo, wt.worktree_path, wt.base_commit)
    assert not (repo / "file").exists()
    (wt.worktree_path / "link").unlink()
    (repo / "file").symlink_to(tmp_path / "outside")
    with pytest.raises((ValueError, RuntimeError)):
        apply_worktree_changes(repo, wt.worktree_path, wt.base_commit)
    assert not (tmp_path / "outside").exists()


@pytest.mark.parametrize("cleanup", ["reject", "delete", "rollback"])
def test_parallel_isolation_cleanup(api, repo, cleanup):
    client, engine = api
    node = {"type": "parallel", "branches": ["a", "b"], "isolate_worktrees": True,
            "edges": [{"to": "gate"}]}
    wf = WorkflowSpec.model_validate({
        "name": "parallel", "entry": "main", "sandbox": {"workspace_root": str(repo)},
        "nodes": {
            "main": node, "gate": {"type": "human_gate"},
            **{b: {"type": "tool", "tool": "fs_write", "args": {"path": "shared.txt", "content": b}}
               for b in node["branches"]},
        },
        "rollback_on_failure": cleanup != "reject",
        "budget": {"max_steps": 2} if cleanup == "rollback" else None,
    })
    run = engine.start(wf)
    url = f"/api/runs/{run.run_id}"
    trees = run.context["_worktrees"]
    assert set(trees) == {"a", "b"}
    if cleanup == "rollback":
        assert run.status == "rolled_back"
    else:
        assert run.status == "waiting_approval"
        for name, tree in trees.items():
            assert (Path(tree["worktree_path"]) / "shared.txt").read_text() == name
        if cleanup == "delete":
            assert client.delete(url).status_code == 200
        else:
            assert client.post(url + "/reject", json={"resume": False}).status_code == 200
    assert all(not Path(t["worktree_path"]).exists() for t in trees.values())
    assert (repo / "shared.txt").read_text() == "original\n"
    if cleanup != "delete":
        assert all(d["status"] == "discarded" for d in client.get(url + "/diffs").json()["diffs"])


def test_edit_pending_plan(api, tmp_path, monkeypatch):
    client, engine = api
    calls = []
    mock_team(monkeypatch, lambda prompt, root: calls.append(prompt) or "done")
    run = engine.start(workflow(tmp_path, team(require_plan_approval=True)))
    assert run.status == "waiting_approval" and not calls
    url = f"/api/runs/{run.run_id}/approve"
    assert client.post(url, json={"edited_plan": {"subtasks": []}}).status_code == 400
    edit = {"strategy": "revised", "subtasks": [
        {"id": "sub_2", "title": "Only", "prompt": "revised task", "tier": "local"},
    ]}
    response = client.post(url, json={"edited_plan": edit, "comment": "ok"})
    assert response.status_code == 200, response.text
    finished = engine.store.get_run(run.run_id)
    assert finished["status"] == "succeeded" and calls == ["revised task"]
    assert finished["context"]["steps"]["main"]["worker_outputs"] == {"sub_2": "done"}


def test_followup_inherits_settings_and_clean_context(api, repo, tmp_path, monkeypatch):
    client, engine = api
    mock_team(monkeypatch, lambda prompt, root: "done", tasks=("one",))
    run = engine.start(workflow(repo, team(verify_command="python3 -V"), budget={"max_steps": 5}))
    assert run.status == "succeeded", run.error
    response = client.post(f"/api/runs/{run.run_id}/followup", json={
        "prompt": "Add tests", "mode": "same", "workspace_root": str(tmp_path),
    })
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["parent_run_id"] == run.run_id and data["run_id"] != run.run_id
    child = engine.store.get_run(data["run_id"])
    assert child["status"] == "succeeded", child["error"]
    assert child["context"]["_parent_run_id"] == run.run_id
    snapshot = child["workflow_snapshot"]
    assert snapshot["sandbox"]["workspace_root"] == str(tmp_path)
    assert snapshot["budget"]["max_steps"] == 5
    assert snapshot["nodes"]["main"]["verify_command"] == "python3 -V"
    prompt = snapshot["nodes"]["main"]["prompt"]
    assert all(s in prompt for s in ("Build feature", "Feature built", "Add tests"))
    (repo / "shared.txt").write_text("changed\n")
    diff = client.get(f"/api/runs/{run.run_id}/diffs").json()["diffs"][0]
    assert diff["worker_id"] == "workspace" and not diff["is_worktree"]


@pytest.mark.parametrize("retries", [0, 1])
def test_verification_repair_in_worker_checkout(api, repo, monkeypatch, retries):
    _, engine = api
    prompts = []

    def worker(prompt, root):
        prompts.append(prompt)
        (root / "test.txt").write_text("fixed" if "Previous verification command failed:" in prompt else "bad")
        return "done"

    mock_team(monkeypatch, worker, tasks=("fix",))
    cmd = ["python3", "-c", "from pathlib import Path; assert Path('test.txt').read_text() == 'fixed', 'broken'"]
    node = team(verify_command=cmd, verify_max_retries=retries, isolate_worktrees=True)
    run = engine.start(workflow(repo, node, rollback_on_failure=False))
    assert len(prompts) == retries + 1
    assert not (repo / "test.txt").exists()
    if retries:
        assert run.status == "succeeded", run.error
        assert "broken" in prompts[1] and "Fix the issue and re-verify." in prompts[1]
    else:
        assert run.status == "failed" and "Verification failed" in run.error


def test_single_harness_verification(api, tmp_path, monkeypatch):
    _, engine = api
    prompts = []
    monkeypatch.setattr(runtime, "resolve_harness_agent", lambda *a, **kw: ({"binary_path": "fake"}, None))
    monkeypatch.setattr(runtime, "build_harness_command", lambda h, path, prompt, **kw: [path, prompt])

    def invoke(node, prepared, sandbox, **hooks):
        prompts.append(prepared.input_data["prompt"])
        if len(prompts) == 2:
            (sandbox.workspace_root / "fixed").touch()
        return "output", None, "fake", None

    monkeypatch.setattr(engine, "_invoke_node", invoke)
    run = engine.start(workflow(tmp_path, {
        "type": "harness", "harness": "fake", "prompt": "repair",
        "verify_command": """python3 -c "import os; assert os.path.exists('fixed')" """,
    }))
    assert run.status == "succeeded", run.error
    assert len(prompts) == 2 and "Previous verification command failed:" in prompts[1]


@pytest.mark.parametrize("cmd", ["", [], "../python", "python|sh", ["npm;ls"]])
def test_invalid_verify_command(cmd):
    with pytest.raises(ValueError):
        runtime._parse_verify_cmd(cmd)


@pytest.mark.parametrize("budget", [{"max_steps": 1}, {"max_total_tokens": 3}])
def test_budget_stops_before_worker(api, tmp_path, monkeypatch, budget):
    _, engine = api
    mock_team(monkeypatch, lambda *args: pytest.fail("worker should not run"))
    run = engine.start(workflow(tmp_path, team(), budget=budget, rollback_on_failure=False))
    assert run.status == "failed" and "BudgetExceededError" in run.error
    assert engine.store.get_run_usage(run.run_id) == {"total_tokens": 3, "executed_steps": 1}
