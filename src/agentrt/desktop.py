"""Native macOS desktop launcher (pywebview + embedded FastAPI server)."""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

import uvicorn

from .server import create_app, ui_state


def _ensure_macos_path() -> None:
    """Ensure Homebrew/framework Python bins are reachable when launched from Finder."""
    current = os.environ.get("PATH", "")
    extras = [
        str(Path.home() / ".local" / "bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/Library/Frameworks/Python.framework/Versions/Current/bin",
        str(Path(sys.executable).resolve().parent),
    ]
    parts = [p for p in current.split(os.pathsep) if p]
    for item in extras:
        if item not in parts and Path(item).exists():
            parts.append(item)
    os.environ["PATH"] = os.pathsep.join(parts)


def _default_app_db_path() -> Path:
    data_dir = Path.home() / ".agentrt"
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir / "runtime.db"


def _pick_free_port(preferred: int = 0) -> int:
    if preferred > 0:
        return preferred
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_server(base_url: str, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{base_url}/api/health", timeout=1.0) as resp:
                if resp.status == 200:
                    return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            last_err = exc
            time.sleep(0.05)
    raise RuntimeError(f"Embedded AgentRT server failed to start: {last_err}")


def launch_desktop(
    *,
    db_path: str | Path | None = None,
    port: int = 0,
    open_browser: bool = False,
    smoke_test: bool = False,
) -> None:
    _ensure_macos_path()
    resolved_db = Path(db_path).expanduser().resolve() if db_path else _default_app_db_path()
    actual_port = _pick_free_port(port)
    base_url = f"http://127.0.0.1:{actual_port}"

    app = create_app(resolved_db)
    config = uvicorn.Config(app, host="127.0.0.1", port=actual_port, log_level="warning")
    server = uvicorn.Server(config)

    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    health = _wait_for_server(base_url)

    if smoke_test:
        with urllib.request.urlopen(f"{base_url}/", timeout=2.0) as resp:
            html_len = len(resp.read())
        server.should_exit = True
        thread.join(timeout=3.0)
        print(json.dumps({"smoke_test": "passed", "health": health, "index_bytes": html_len}))
        return

    if open_browser:
        webbrowser.open(base_url)
        try:
            while thread.is_alive():
                time.sleep(0.3)
        except KeyboardInterrupt:
            server.should_exit = True
        return

    import webview

    state = ui_state()

    def dimension(key: str, default: int, minimum: int) -> int:
        value = state.get(key)
        return value if isinstance(value, int) and value >= minimum else default

    window = webview.create_window(
        title="AgentRT — Durable Agent Runtime",
        url=base_url,
        width=dimension("width", 1260, 920),
        height=dimension("height", 820, 620),
        min_size=(920, 620),
    )
    def on_closing() -> None:
        engine = app.state.engine
        for rid in engine.active_run_ids():
            engine.cancel(rid)
        try:
            ui_state(width=int(window.width), height=int(window.height))
        except OSError:
            pass
        # Allow subprocess monitors to kill their process groups before daemon threads exit.
        deadline = time.monotonic() + 3
        while engine.active_run_ids() and time.monotonic() < deadline:
            time.sleep(0.05)

    window.events.closing += on_closing
    try:
        webview.start()
    finally:
        server.should_exit = True
        thread.join(timeout=3.0)


def main(argv: list[str] | None = None) -> None:
    args_list = list(sys.argv[1:] if argv is None else argv)
    # Allow the frozen macOS .app binary to also run CLI commands (e.g. `AgentRT --cli status ...`)
    if args_list and args_list[0] == "--cli":
        from .cli import main as cli_main

        cli_main.main(args=args_list[1:], prog_name="agentrt")
        return

    parser = argparse.ArgumentParser(description="AgentRT Desktop Application")
    parser.add_argument("--db", default=None, help="Path to SQLite runtime DB")
    parser.add_argument("--port", type=int, default=0, help="Local HTTP port (0 = auto)")
    parser.add_argument("--browser", action="store_true", help="Open in browser instead of native window")
    parser.add_argument("--smoke-test", action="store_true", help="Start embedded server, verify health, and exit")
    parsed = parser.parse_args(args_list)

    launch_desktop(
        db_path=parsed.db,
        port=parsed.port,
        open_browser=parsed.browser,
        smoke_test=parsed.smoke_test,
    )


if __name__ == "__main__":
    main()
