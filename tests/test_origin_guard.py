"""A foreign web page must not start Goose sessions through the REST API."""

from __future__ import annotations

import json

import httpx
import pytest


def _post(live_server, path, body, origin):
    headers = {"Content-Type": "text/plain"}
    if origin:
        headers["Origin"] = origin
    return httpx.post(live_server + path, content=json.dumps(body), headers=headers, timeout=20)


@pytest.mark.parametrize("origin", ["https://evil.example", "http://evil.example:10948", "null"])
@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/api/sessions/start", {"prompt": "hello"}),
        ("/api/recipes/run", {"recipe_path": __file__}),
        ("/mcp/", {}),
    ],
)
def test_foreign_page_is_refused(live_server, fake_goose, path, body, origin):
    assert _post(live_server, path, body, origin).status_code == 403
    assert not (fake_goose.folder / "argv.json").exists()


@pytest.mark.parametrize(
    "origin", [None, "http://goliath:10949", "http://localhost:10949", "http://tauri.localhost"]
)
def test_dashboard_and_local_clients_can_start_a_session(live_server, fake_goose, origin):
    response = _post(live_server, "/api/sessions/start", {"prompt": "hello"}, origin)
    assert response.status_code == 200
