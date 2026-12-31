"""
Starlette 1.0 REST backend for goose-mcp webapp.
No FastAPI, no Pydantic - plain dicts, dataclasses, lifespan pattern.
"""

from __future__ import annotations

import csv
import io
import logging
import os
import time
from collections import deque
from contextlib import asynccontextmanager
from uuid import uuid4

import uvicorn
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.staticfiles import StaticFiles

from goose_mcp import goose_runner
from goose_mcp.config import get_settings
from goose_mcp.origin_guard import OriginGuard

log = logging.getLogger(__name__)
cfg = get_settings()


class ActivityLog:
    def __init__(self, max_entries=2000):
        self.max_entries = max_entries
        self._entries = deque(maxlen=max_entries)

    def add(self, level, kind, detail, meta=None):
        eid = f"{time.time():.6f}.{uuid4().hex[:6]}"
        self._entries.append(
            {
                "id": eid,
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()),
                "level": level.upper(),
                "kind": kind,
                "detail": detail,
                "meta": meta or {},
            }
        )
        return eid

    def info(self, kind, detail, **meta):
        return self.add("INFO", kind, detail, meta)

    def warn(self, kind, detail, **meta):
        return self.add("WARNING", kind, detail, meta)

    def error(self, kind, detail, **meta):
        return self.add("ERROR", kind, detail, meta)

    def query(
        self, limit=50, offset=0, level=None, kind=None, search=None, sort="desc", after_id=None
    ):
        entries = list(self._entries)
        if after_id:
            try:
                at = float(after_id.split(".")[0])
                entries = [e for e in entries if float(e["id"].split(".")[0]) > at]
            except Exception:
                pass
        if level:
            lo = {"DEBUG": 0, "INFO": 1, "WARNING": 2, "ERROR": 3}
            ml = lo.get(level.upper(), 1)
            entries = [e for e in entries if lo.get(e["level"], 1) >= ml]
        if kind:
            entries = [e for e in entries if e["kind"] == kind]
        if search:
            q = search.lower()
            entries = [e for e in entries if q in e["detail"].lower()]
        entries.sort(key=lambda e: e["id"], reverse=(sort == "desc"))
        total = len(entries)
        page = entries[offset : offset + limit]
        return {
            "entries": page,
            "total": total,
            "limit": limit,
            "offset": offset,
            "max_entries": self.max_entries,
            "sort": sort,
        }

    def stats(self):
        levels, kinds = {}, {}
        for e in self._entries:
            levels[e["level"]] = levels.get(e["level"], 0) + 1
            kinds[e["kind"]] = kinds.get(e["kind"], 0) + 1
        return {
            "total": len(self._entries),
            "max_entries": self.max_entries,
            "levels": levels,
            "kinds": kinds,
        }

    def clear(self):
        self._entries.clear()


activity_log = ActivityLog()


class ActivityLogHandler(logging.Handler):
    """Feeds goose_mcp log records into the activity log shown on the Logs page."""

    def emit(self, record):
        kind = "session" if record.name == goose_runner.__name__ else "server"
        activity_log.add(record.levelname, kind, record.getMessage())


# ── Lifespan ───────────────────────────────────────────────────────────────────


@asynccontextmanager
async def lifespan(app):
    os.makedirs(cfg.data_dir, exist_ok=True)
    package_log = logging.getLogger("goose_mcp")
    package_log.setLevel(getattr(logging, cfg.log_level.upper(), logging.INFO))
    handler = ActivityLogHandler()
    package_log.addHandler(handler)
    log.info("goose-mcp API starting on :%s", cfg.backend_port)
    # Mounted apps do not get their own lifespan run; without it every /mcp
    # request fails with 500 (fleet BUG-038).
    async with _mcp_asgi.router.lifespan_context(_mcp_asgi):
        yield
    log.info("goose-mcp API shutting down")
    package_log.removeHandler(handler)


# ── Route handlers ─────────────────────────────────────────────────────────────


async def health(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok", "service": "goose-mcp"})


async def capabilities(request: Request) -> JSONResponse:
    """Runtime feature flags consumed by the webapp."""
    goose_bin = goose_runner.find_goose_bin(cfg.goose_bin)
    return JSONResponse(
        {
            "goose_available": goose_bin is not None,
            "goose_bin": goose_bin or "",
            "data_dir": cfg.data_dir,
            "prefab_apps": cfg.goose_prefab_apps,
            "backend_port": cfg.backend_port,
            "frontend_port": cfg.frontend_port,
        }
    )


async def version(request: Request) -> JSONResponse:
    goose_bin = goose_runner.find_goose_bin(cfg.goose_bin)
    if not goose_bin:
        return JSONResponse({"available": False, "error": "goose not found"})
    info = await goose_runner.goose_version(goose_bin)
    info["bin_path"] = goose_bin
    return JSONResponse(info)


async def sessions_list(request: Request) -> JSONResponse:
    limit = int(request.query_params.get("limit", 20))
    sessions = goose_runner.list_sessions(limit)
    return JSONResponse(
        {
            "sessions": [s.to_dict() for s in sessions],
            "count": len(sessions),
        }
    )


async def saved_sessions_list(request: Request) -> JSONResponse:
    """Sessions stored by goose itself, including ones not started here."""
    raw_limit = request.query_params.get("limit", "20")
    if not raw_limit.isdecimal() or not 1 <= int(raw_limit) <= 100:
        return JSONResponse({"error": "limit must be between 1 and 100"}, status_code=400)
    goose_bin = goose_runner.find_goose_bin(cfg.goose_bin)
    if not goose_bin:
        return JSONResponse({"error": "goose binary not found"}, status_code=503)
    try:
        return JSONResponse(await goose_runner.list_saved_sessions(goose_bin, int(raw_limit)))
    except (OSError, RuntimeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=502)


async def session_get(request: Request) -> JSONResponse:
    sid = request.path_params["session_id"]
    rec = goose_runner.get_session(sid)
    if not rec:
        return JSONResponse({"error": f"Session '{sid}' not found"}, status_code=404)
    return JSONResponse(rec.to_dict())


async def session_start(request: Request) -> JSONResponse:
    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)

    prompt = data.get("prompt", "").strip()
    if not prompt:
        return JSONResponse({"error": "prompt is required"}, status_code=400)

    goose_bin = goose_runner.find_goose_bin(cfg.goose_bin)
    if not goose_bin:
        return JSONResponse(
            {"error": "goose binary not found - install goose first"}, status_code=503
        )

    rec = await goose_runner.start_session(
        goose_bin=goose_bin,
        data_dir=cfg.data_dir,
        prompt=prompt,
        provider=data.get("provider") or None,
        model=data.get("model") or None,
    )
    return JSONResponse(
        {"id": rec.id, "status": rec.status, "pid": rec.pid, "started_at": rec.started_at}
    )


async def recipe_run(request: Request) -> JSONResponse:
    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)

    recipe_path = data.get("recipe_path", "").strip()
    if not recipe_path:
        return JSONResponse({"error": "recipe_path is required"}, status_code=400)
    if not os.path.isfile(recipe_path):
        return JSONResponse({"error": f"Recipe not found: {recipe_path}"}, status_code=404)
    params = data.get("params") or {}
    if not isinstance(params, dict) or not all(isinstance(v, str) for v in params.values()):
        return JSONResponse(
            {"error": "params must be an object with string values"}, status_code=400
        )

    goose_bin = goose_runner.find_goose_bin(cfg.goose_bin)
    if not goose_bin:
        return JSONResponse({"error": "goose binary not found"}, status_code=503)

    rec = await goose_runner.run_recipe(
        goose_bin=goose_bin, data_dir=cfg.data_dir, recipe_path=recipe_path, params=params
    )
    return JSONResponse({"id": rec.id, "status": rec.status, "recipe": recipe_path})


async def providers_list(request: Request) -> JSONResponse:
    goose_bin = goose_runner.find_goose_bin(cfg.goose_bin) or ""
    providers = await goose_runner.list_providers(goose_bin)
    return JSONResponse({"providers": providers, "count": len(providers)})


async def api_log_query(request: Request) -> JSONResponse:
    limit = int(request.query_params.get("limit", 50))
    offset = int(request.query_params.get("offset", 0))
    level = request.query_params.get("level")
    kind = request.query_params.get("kind")
    search = request.query_params.get("search")
    sort = request.query_params.get("sort", "desc")
    after_id = request.query_params.get("after_id")
    return JSONResponse(
        activity_log.query(
            limit=limit,
            offset=offset,
            level=level,
            kind=kind,
            search=search,
            sort=sort,
            after_id=after_id,
        )
    )


async def api_log_stats(request: Request) -> JSONResponse:
    return JSONResponse(activity_log.stats())


async def api_log_export(request: Request) -> Response:
    q = request.query_params
    fmt = q.get("format", "json")
    if fmt not in ("json", "csv"):
        return JSONResponse({"error": "format must be json or csv"}, status_code=400)
    entries = activity_log.query(
        limit=activity_log.max_entries,
        level=q.get("level"),
        kind=q.get("kind"),
        search=q.get("search"),
    )["entries"]
    if fmt == "json":
        return JSONResponse(entries)
    out = io.StringIO()
    fields = ["id", "timestamp", "level", "kind", "detail"]
    writer = csv.DictWriter(out, fields, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(entries)
    return Response(out.getvalue(), media_type="text/csv")


async def api_log_clear(request: Request) -> JSONResponse:
    activity_log.clear()
    return JSONResponse({"success": True})


async def extensions_list(request: Request) -> JSONResponse:
    goose_bin = goose_runner.find_goose_bin(cfg.goose_bin) or ""
    extensions = await goose_runner.list_extensions(goose_bin)
    return JSONResponse({"extensions": extensions, "count": len(extensions)})


# ── App ────────────────────────────────────────────────────────────────────────

routes = [
    Route("/api/health", health),
    Route("/api/capabilities", capabilities),
    Route("/api/version", version),
    Route("/api/sessions", sessions_list, methods=["GET"]),
    Route("/api/sessions/start", session_start, methods=["POST"]),
    Route("/api/sessions/saved", saved_sessions_list, methods=["GET"]),
    Route("/api/sessions/{session_id}", session_get, methods=["GET"]),
    Route("/api/recipes/run", recipe_run, methods=["POST"]),
    Route("/api/providers", providers_list, methods=["GET"]),
    Route("/api/extensions", extensions_list, methods=["GET"]),
    Route("/api/logs", api_log_query, methods=["GET"]),
    Route("/api/logs", api_log_clear, methods=["DELETE"]),
    Route("/api/logs/export", api_log_export, methods=["GET"]),
    Route("/api/logs/stats", api_log_stats, methods=["GET"]),
    Route("/api/logs/clear", api_log_clear, methods=["POST"]),
]

# Mount MCP ASGI server at /mcp
from goose_mcp.server import mcp as _mcp_server

_mcp_asgi = _mcp_server.http_app(path="/")


class McpPathAlias:
    """Serve /mcp as well as /mcp/ (fleet BUG-083).

    Mount("/mcp") does not match the bare path, which would then fall through
    to the webapp mounted at "/" and answer 405.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] == "/mcp":
            scope = {**scope, "path": "/mcp/", "raw_path": b"/mcp/"}
        await self.app(scope, receive, send)


# localhost, the Tauri shell, and the LAN and Tailscale addresses the fleet uses
ALLOWED_ORIGIN_REGEX = (
    r"https?://(?:[a-zA-Z0-9-]+\.ts\.net|.*?\.tail-[a-f0-9]+\.ts\.net|"
    r"tauri\.localhost|localhost|127\.0\.0\.1|192\.168\.\d{1,3}\.\d{1,3}|"
    r"10\.\d{1,3}\.\d{1,3}\.\d{1,3}|100\.\d{1,3}\.\d{1,3}\.\d{1,3})"
    r"(?::\d+)?$|^tauri://localhost$"
)

app = Starlette(
    routes=routes,
    lifespan=lifespan,
    middleware=[
        Middleware(
            OriginGuard,
            allow_origins=["http://goliath:10949"],
            allow_origin_regex=ALLOWED_ORIGIN_REGEX,
        ),
        Middleware(McpPathAlias),
    ],
)
app.mount("/mcp", app=_mcp_asgi)

# Serve built frontend if dist/ exists
_dist = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "dist"
)
if os.path.isdir(_dist):
    app.mount("/", StaticFiles(directory=_dist, html=True), name="spa")


def main() -> None:
    logging.basicConfig(level=getattr(logging, cfg.log_level.upper(), logging.INFO))
    uvicorn.run(
        "goose_mcp.api:app",
        host="127.0.0.1",
        port=cfg.backend_port,
        log_level=cfg.log_level.lower(),
        reload=False,
    )


if __name__ == "__main__":
    main()
