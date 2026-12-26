"""Shared fixtures: a fake goose executable and a live HTTP server."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest
import uvicorn

from goose_mcp import goose_runner
from goose_mcp.config import get_settings

# Stands in for the goose CLI. Records its argv, then answers like goose v1.64.0.
FAKE_GOOSE = """\
import json, pathlib, sys
here = pathlib.Path(__file__).parent
args = sys.argv[1:]
(here / "argv.json").write_text(json.dumps(args), encoding="utf-8")
if args[:2] == ["session", "list"]:
    if (here / "fail").exists():
        print("database is locked", file=sys.stderr)
        sys.exit(3)
    rows = json.loads((here / "sessions.json").read_text(encoding="utf-8"))
    print(json.dumps(rows[: int(args[args.index("--limit") + 1])]))
else:
    print("fake goose ran")
"""


class FakeGoose:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        script = folder / "fake_goose.py"
        script.write_text(FAKE_GOOSE, encoding="utf-8")
        if os.name == "nt":
            exe = folder / "goose.cmd"
            exe.write_text(f'@"{sys.executable}" "{script}" %*\n', encoding="utf-8")
        else:
            exe = folder / "goose"
            exe.write_text(
                f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8"
            )
            exe.chmod(0o755)
        self.path = str(exe)
        self.set_sessions([])

    def set_sessions(self, rows: list[dict]) -> None:
        (self.folder / "sessions.json").write_text(json.dumps(rows), encoding="utf-8")

    def fail_session_list(self) -> None:
        (self.folder / "fail").touch()

    @property
    def argv(self) -> list[str]:
        return json.loads((self.folder / "argv.json").read_text(encoding="utf-8"))


@pytest.fixture
def fake_goose(tmp_path, monkeypatch) -> FakeGoose:
    folder = tmp_path / "goose-bin"
    folder.mkdir()
    fake = FakeGoose(folder)
    monkeypatch.setattr(get_settings(), "goose_bin", fake.path)
    monkeypatch.setattr(get_settings(), "data_dir", str(tmp_path / "data"))
    monkeypatch.setattr(goose_runner, "_sessions", {})
    return fake


@pytest.fixture
def goose_config(tmp_path, monkeypatch):
    """Write a config.yaml where goose would read it, isolated from the real one."""
    root = tmp_path / "goose-root"
    (root / "config").mkdir(parents=True)
    monkeypatch.setenv("GOOSE_PATH_ROOT", str(root))
    monkeypatch.delenv("GOOSE_PROVIDER", raising=False)
    monkeypatch.delenv("GOOSE_MODEL", raising=False)

    def write(text: str) -> str:
        path = root / "config" / "config.yaml"
        path.write_text(text, encoding="utf-8")
        return str(path)

    return write


@pytest.fixture(scope="session")
def live_server(tmp_path_factory):
    """Run the real app under uvicorn on a free port; yields its base URL."""
    get_settings().data_dir = str(tmp_path_factory.mktemp("data"))
    from goose_mcp.api import app

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        assert thread.is_alive() and time.monotonic() < deadline, "server did not start"
        time.sleep(0.05)
    port = server.servers[0].sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=10)
