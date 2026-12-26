"""goose_runner: config location, config parsing, recipe params, saved sessions."""

from __future__ import annotations

import asyncio
import os

import pytest

from goose_mcp import goose_runner

LEGACY_CONFIG = """\
extensions:
  developer:
    enabled: true
    type: builtin
    name: developer
    display_name: Developer
  memory:
    enabled: false
    type: builtin
    name: memory
    display_name: Memory
  unnamed:
    enabled: true
    type: stdio
GOOSE_PROVIDER: local
GOOSE_MODEL: gemma
"""

CURRENT_CONFIG = """\
active_provider: openai
providers:
  openai: {enabled: true, model: gpt-4o, configured: true}
  ollama: {enabled: true, model: qwen3.5, configured: true}
GOOSE_PROVIDER: stale-legacy-value
"""


async def _finished(session_id: str):
    for _ in range(200):
        rec = goose_runner.get_session(session_id)
        if rec.status != "running":
            return rec
        await asyncio.sleep(0.05)
    raise AssertionError("session did not finish")


@pytest.mark.skipif(os.name != "nt", reason="Windows config location")
def test_windows_config_is_under_appdata_block_goose(tmp_path, monkeypatch):
    monkeypatch.delenv("GOOSE_PATH_ROOT", raising=False)
    monkeypatch.setenv("APPDATA", str(tmp_path))
    expected = tmp_path / "Block" / "goose" / "config" / "config.yaml"
    assert goose_runner._goose_config_path() == str(expected)


async def test_legacy_provider_keys_are_read(goose_config):
    path = goose_config(LEGACY_CONFIG)
    assert await goose_runner.list_providers("") == [
        {"name": "local", "model": "gemma", "active": True, "config_path": path}
    ]


async def test_structured_providers_win_over_legacy_key(goose_config):
    path = goose_config(CURRENT_CONFIG)
    assert await goose_runner.list_providers("") == [
        {"name": "openai", "model": "gpt-4o", "active": True, "config_path": path},
        {"name": "ollama", "model": "qwen3.5", "active": False, "config_path": path},
    ]


async def test_disabled_provider_is_not_listed(goose_config):
    goose_config("providers:\n  openai: {enabled: false, model: x, configured: false}\n")
    assert await goose_runner.list_providers("") == []


async def test_provider_env_vars_override_config(goose_config, monkeypatch):
    goose_config(CURRENT_CONFIG)
    monkeypatch.setenv("GOOSE_PROVIDER", "ollama")
    monkeypatch.setenv("GOOSE_MODEL", "llama4")
    active = [p for p in await goose_runner.list_providers("") if p["active"]]
    assert [(p["name"], p["model"]) for p in active] == [("ollama", "llama4")]


async def test_only_enabled_extensions_listed_once(goose_config):
    goose_config(LEGACY_CONFIG)
    assert await goose_runner.list_extensions("") == [
        {"name": "developer", "type": "builtin"},
        {"name": "unnamed", "type": "stdio"},
    ]


async def test_malformed_config_is_reported(goose_config):
    goose_config("extensions: [unclosed\n")
    assert "error" in (await goose_runner.list_providers(""))[0]
    assert "error" in (await goose_runner.list_extensions(""))[0]


async def test_recipe_params_reach_the_goose_command_line(fake_goose, tmp_path):
    rec = await goose_runner.run_recipe(
        fake_goose.path,
        str(tmp_path / "data"),
        "task.yaml",
        params={"name": "two words", "query": "a=b"},
    )
    assert (await _finished(rec.id)).status == "completed"
    assert fake_goose.argv == [
        "run",
        "--recipe",
        "task.yaml",
        "--params",
        "name=two words",
        "--params",
        "query=a=b",
    ]


SAVED = [
    {
        "id": f"20261220_{n}",
        "name": f"Session {n}",
        "working_dir": "D:\\work",
        "created_at": "2026-12-20T10:00:00Z",
        "updated_at": "2026-12-20T11:00:00Z",
        "message_count": n,
        "provider_name": "openai",
        "system_prompt_override": "PRIVATE",
        "extension_data": {"big": "blob"},
    }
    for n in range(3)
]


async def test_saved_sessions_are_summarised(fake_goose):
    fake_goose.set_sessions(SAVED[:1])
    result = await goose_runner.list_saved_sessions(fake_goose.path, limit=5)
    assert result == {
        "sessions": [
            {
                "id": "20261220_0",
                "name": "Session 0",
                "working_dir": "D:\\work",
                "created_at": "2026-12-20T10:00:00Z",
                "updated_at": "2026-12-20T11:00:00Z",
                "message_count": 0,
                "provider_name": "openai",
            }
        ],
        "count": 1,
        "has_more": False,
    }


async def test_saved_sessions_report_when_more_exist(fake_goose):
    fake_goose.set_sessions(SAVED)
    result = await goose_runner.list_saved_sessions(fake_goose.path, limit=2)
    assert (result["count"], result["has_more"]) == (2, True)


async def test_saved_sessions_surface_the_cli_error(fake_goose):
    fake_goose.fail_session_list()
    with pytest.raises(RuntimeError, match="database is locked"):
        await goose_runner.list_saved_sessions(fake_goose.path)
