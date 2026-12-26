"""REST and MCP over HTTP, against the real app running under uvicorn."""

from __future__ import annotations

import csv
import io
import json

import httpx
import pytest
from fastmcp import Client

SAVED = [{"id": "s1", "name": "First", "message_count": 4}]


@pytest.fixture
def http(live_server):
    with httpx.Client(base_url=live_server, timeout=20) as client:
        yield client


@pytest.fixture
def recipe(tmp_path):
    path = tmp_path / "task.yaml"
    path.write_text("version: 1.0\ntitle: t\ndescription: d\nprompt: p\n", encoding="utf-8")
    return str(path)


@pytest.mark.parametrize("path", ["/mcp", "/mcp/"])
async def test_mcp_client_connects_over_http(live_server, path):
    async with Client(live_server + path) as client:
        names = {t.name for t in await client.list_tools()}
    assert {"goose_version", "goose_saved_session_list"} <= names


async def test_mcp_saved_session_tool(live_server, fake_goose):
    fake_goose.set_sessions(SAVED)
    async with Client(live_server + "/mcp") as client:
        result = await client.call_tool("goose_saved_session_list", {"limit": 5})
    assert result.data["success"] is True
    assert result.data["sessions"][0]["name"] == "First"


async def test_mcp_saved_session_tool_reports_failure(live_server, fake_goose):
    fake_goose.fail_session_list()
    async with Client(live_server + "/mcp") as client:
        result = await client.call_tool("goose_saved_session_list", {})
    assert result.data["success"] is False
    assert "database is locked" in result.data["error"]


async def test_mcp_recipe_tool_accepts_params(live_server, fake_goose, recipe):
    async with Client(live_server + "/mcp") as client:
        result = await client.call_tool(
            "goose_recipe_run", {"recipe_path": recipe, "params": {"name": "x"}}
        )
        await _wait_finished(client, result.data["id"])
    assert fake_goose.argv[-2:] == ["--params", "name=x"]


async def _wait_finished(client: Client, session_id: str) -> None:
    import asyncio

    for _ in range(200):
        res = await client.call_tool("goose_session_status", {"session_id": session_id})
        if res.data["status"] != "running":
            return
        await asyncio.sleep(0.05)
    raise AssertionError("session did not finish")


def test_rest_saved_sessions(http, fake_goose):
    fake_goose.set_sessions(SAVED)
    body = http.get("/api/sessions/saved?limit=5").json()
    assert (body["count"], body["sessions"][0]["id"]) == (1, "s1")


@pytest.mark.parametrize("limit", ["abc", "0", "101"])
def test_rest_saved_sessions_rejects_bad_limit(http, fake_goose, limit):
    assert http.get(f"/api/sessions/saved?limit={limit}").status_code == 400


def test_rest_saved_sessions_reports_cli_failure(http, fake_goose):
    fake_goose.fail_session_list()
    resp = http.get("/api/sessions/saved")
    assert resp.status_code == 502
    assert "database is locked" in resp.json()["error"]


@pytest.mark.parametrize("params", [["a"], {"a": 1}, "a=b"])
def test_rest_recipe_rejects_malformed_params(http, fake_goose, recipe, params):
    resp = http.post("/api/recipes/run", json={"recipe_path": recipe, "params": params})
    assert resp.status_code == 400


def _run_recipe(http, recipe) -> str:
    resp = http.post("/api/recipes/run", json={"recipe_path": recipe, "params": {"a": "1"}})
    assert resp.status_code == 200
    return resp.json()["id"]


def test_starting_a_session_is_logged(http, fake_goose, recipe):
    session_id = _run_recipe(http, recipe)
    entries = http.get(f"/api/logs?kind=session&search={session_id}").json()["entries"]
    assert any("started" in e["detail"] for e in entries)


def test_log_export_json(http, fake_goose, recipe):
    session_id = _run_recipe(http, recipe)
    resp = http.get(f"/api/logs/export?format=json&search={session_id}")
    assert resp.status_code == 200
    assert all(session_id in e["detail"] for e in json.loads(resp.text))
    assert json.loads(resp.text)


def test_log_export_csv(http, fake_goose, recipe):
    session_id = _run_recipe(http, recipe)
    resp = http.get(f"/api/logs/export?format=csv&search={session_id}")
    rows = list(csv.DictReader(io.StringIO(resp.text)))
    assert rows and rows[0]["kind"] == "session"


def test_log_export_rejects_unknown_format(http):
    assert http.get("/api/logs/export?format=xml").status_code == 400


def test_clear_empties_the_log(http, fake_goose, recipe):
    session_id = _run_recipe(http, recipe)
    assert http.delete("/api/logs").status_code == 200
    entries = http.get(f"/api/logs?search=Session {session_id} started").json()["entries"]
    assert entries == []


@pytest.mark.parametrize("path", ["/mcp", "/mcp/"])
def test_mcp_endpoint_answers_without_redirect(http, path):
    # A redirect here turns into 405 as soon as a built webapp is mounted at "/".
    resp = http.post(
        path,
        headers={"accept": "application/json, text/event-stream"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        },
    )
    assert resp.status_code == 200
