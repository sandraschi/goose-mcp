"""
goose CLI wrapper - subprocess management, binary detection, session tracking.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime

import yaml

log = logging.getLogger(__name__)


@dataclass
class SessionRecord:
    id: str
    status: str  # running | completed | failed
    prompt: str
    recipe: str | None
    provider: str | None
    model: str | None
    started_at: str
    ended_at: str | None = None
    output: str = ""
    exit_code: int | None = None
    pid: int | None = None

    def to_dict(self) -> dict:
        return asdict(self)


# In-memory session store (keyed by session id)
_sessions: dict[str, SessionRecord] = {}
# Running subprocess handles
_procs: dict[str, asyncio.subprocess.Process] = {}


def find_goose_bin(override: str = "") -> str | None:
    """Locate the goose binary. Returns None if not found."""
    if override:
        if os.path.isfile(override):
            return override
        log.warning("GOOSE_BIN override '%s' not found", override)

    # Common install locations
    candidates = [
        # Windows: goose installs to %USERPROFILE%\.local\bin
        os.path.expandvars(r"%USERPROFILE%\.local\bin\goose.exe"),
        os.path.expandvars(r"%USERPROFILE%\.local\bin\goose"),
        # Fallback: PATH lookup
    ]

    for c in candidates:
        if os.path.isfile(c):
            return c

    # Try PATH
    found = shutil.which("goose") or shutil.which("goose.exe")
    return found


async def goose_version(goose_bin: str) -> dict:
    """Run `goose --version` and return parsed info."""
    try:
        proc = await asyncio.create_subprocess_exec(
            goose_bin,
            "--version",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=10)
        raw = (stdout or stderr).decode("utf-8", errors="replace").strip()
        return {"raw": raw, "available": proc.returncode == 0}
    except Exception as exc:
        return {"raw": str(exc), "available": False}


async def list_providers(goose_bin: str) -> list[dict]:
    """Return the active provider first, then the other enabled ones, from goose config.

    Same precedence as goose: environment, `active_provider` + `providers` map,
    then the legacy top-level GOOSE_PROVIDER / GOOSE_MODEL keys.
    """
    config_path = _goose_config_path()
    if not os.path.isfile(config_path):
        return [{"note": "no config file found", "searched": config_path}]
    try:
        config = _load_goose_config(config_path)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        return [{"error": str(exc)}]

    entries = {k: v for k, v in _mapping(config, "providers").items() if isinstance(v, dict)}
    active = (
        os.getenv("GOOSE_PROVIDER") or config.get("active_provider") or config.get("GOOSE_PROVIDER")
    )
    providers = []
    if active:
        model = (
            os.getenv("GOOSE_MODEL")
            or entries.get(active, {}).get("model")
            or config.get("GOOSE_MODEL")
        )
        providers.append(
            {"name": active, "model": model, "active": True, "config_path": config_path}
        )
    for name, entry in entries.items():
        if name != active and entry.get("enabled"):
            providers.append(
                {
                    "name": name,
                    "model": entry.get("model"),
                    "active": False,
                    "config_path": config_path,
                }
            )
    return providers


async def list_extensions(goose_bin: str) -> list[dict]:
    """Return the enabled extensions from goose config."""
    config_path = _goose_config_path()
    if not os.path.isfile(config_path):
        return []
    try:
        config = _load_goose_config(config_path)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        return [{"error": str(exc)}]
    return [
        {"name": entry.get("name") or key, "type": entry.get("type")}
        for key, entry in _mapping(config, "extensions").items()
        if isinstance(entry, dict) and entry.get("enabled")
    ]


# `goose session list` returns whole session records, including system prompts
# and extension state. Only these fields are passed on.
_SAVED_SESSION_FIELDS = (
    "id",
    "name",
    "working_dir",
    "created_at",
    "updated_at",
    "message_count",
    "provider_name",
)


async def list_saved_sessions(goose_bin: str, limit: int = 20) -> dict:
    """List the sessions goose itself has stored, most recent first.

    Raises RuntimeError if the goose CLI fails, times out or returns non-JSON.
    """
    proc = await asyncio.create_subprocess_exec(
        goose_bin,
        "session",
        "list",
        "--format",
        "json",
        "--limit",
        str(limit + 1),  # one extra row tells us whether more exist
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=30)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise RuntimeError("goose session list timed out after 30 s") from None
    if proc.returncode != 0:
        detail = stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"goose session list failed (exit {proc.returncode}): {detail}")
    try:
        rows = json.loads(stdout)
    except ValueError as exc:
        raise RuntimeError(f"goose session list returned invalid JSON: {exc}") from exc

    sessions = [{k: row[k] for k in _SAVED_SESSION_FIELDS if k in row} for row in rows[:limit]]
    return {"sessions": sessions, "count": len(sessions), "has_more": len(rows) > limit}


async def start_session(
    goose_bin: str,
    data_dir: str,
    prompt: str,
    provider: str | None = None,
    model: str | None = None,
    recipe_path: str | None = None,
    params: dict[str, str] | None = None,
) -> SessionRecord:
    """Spawn `goose run` with the given prompt or recipe."""
    session_id = str(uuid.uuid4())[:8]
    now = datetime.now(UTC).isoformat()

    args = [goose_bin, "run"]
    if provider:
        args += ["--provider", provider]
    if model:
        args += ["--model", model]
    if recipe_path:
        args += ["--recipe", recipe_path]
        for key, value in (params or {}).items():
            args += ["--params", f"{key}={value}"]
    else:
        args += ["--text", prompt]

    log_path = os.path.join(data_dir, f"session-{session_id}.log")
    os.makedirs(data_dir, exist_ok=True)

    rec = SessionRecord(
        id=session_id,
        status="running",
        prompt=prompt,
        recipe=recipe_path,
        provider=provider,
        model=model,
        started_at=now,
    )
    _sessions[session_id] = rec

    try:
        log_file = open(log_path, "w", encoding="utf-8")
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=log_file,
            stderr=asyncio.subprocess.STDOUT,
        )
        rec.pid = proc.pid
        _procs[session_id] = proc
        log.info("Session %s started, PID %s", session_id, proc.pid)

        # Background task to wait for completion
        asyncio.create_task(_watch_session(session_id, proc, log_path, log_file))
    except Exception as exc:
        rec.status = "failed"
        rec.output = str(exc)
        rec.ended_at = datetime.now(UTC).isoformat()
        log.error("Session %s failed to start: %s", session_id, exc)

    return rec


async def _watch_session(
    session_id: str,
    proc: asyncio.subprocess.Process,
    log_path: str,
    log_file,
) -> None:
    try:
        await proc.wait()
        log_file.close()
        rec = _sessions.get(session_id)
        if rec:
            rec.exit_code = proc.returncode
            rec.status = "completed" if proc.returncode == 0 else "failed"
            rec.ended_at = datetime.now(UTC).isoformat()
            if os.path.isfile(log_path):
                with open(log_path, encoding="utf-8", errors="replace") as f:
                    rec.output = f.read()[-8000:]  # keep last 8k chars
        _procs.pop(session_id, None)
        log.info("Session %s finished (exit %s)", session_id, proc.returncode)
    except Exception as exc:
        log.error("Session watcher error for %s: %s", session_id, exc)


def get_session(session_id: str) -> SessionRecord | None:
    return _sessions.get(session_id)


def list_sessions(limit: int = 20) -> list[SessionRecord]:
    all_s = sorted(_sessions.values(), key=lambda s: s.started_at, reverse=True)
    return all_s[:limit]


async def run_recipe(
    goose_bin: str, data_dir: str, recipe_path: str, params: dict[str, str] | None = None
) -> SessionRecord:
    """Run a goose recipe YAML by path."""
    return await start_session(
        goose_bin=goose_bin,
        data_dir=data_dir,
        prompt=f"recipe:{recipe_path}",
        recipe_path=recipe_path,
        params=params,
    )


def _goose_config_path() -> str:
    """Return where goose keeps config.yaml (crates/goose/src/config/paths.rs upstream)."""
    if root := os.getenv("GOOSE_PATH_ROOT"):
        return os.path.join(root, "config", "config.yaml")
    home = os.path.expanduser("~")
    if os.name == "nt":
        appdata = os.getenv("APPDATA") or os.path.join(home, "AppData", "Roaming")
        return os.path.join(appdata, "Block", "goose", "config", "config.yaml")
    base = os.getenv("XDG_CONFIG_HOME") or os.path.join(home, ".config")
    return os.path.join(base, "goose", "config.yaml")


def _load_goose_config(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        config = yaml.safe_load(f) or {}
    if not isinstance(config, dict):
        raise ValueError(f"{path} is not a YAML mapping")
    return config


def _mapping(config: dict, key: str) -> dict:
    value = config.get(key)
    return value if isinstance(value, dict) else {}
