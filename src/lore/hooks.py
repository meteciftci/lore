"""Authenticated hook endpoint: agent-specific session context for hook clients."""

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from lore.agent_rule import RULE
from lore.core.service import Service
from lore.core.session_registry import SessionRegistry

PREFIX = "/hook/"
BUDGET = 0.5
_MAX_BODY = 64 * 1024
_EVENTS = {"session-start", "user-prompt", "pre-compact", "session-end", "stop"}
_AGENTS = {"claude", "codex", "agy"}


def shape(agent: str, text: str) -> dict:
    if agent == "agy":
        return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}
    return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}}


def session_text(service: Service, cwd: str | None) -> str:
    try:
        context = service.get_context(cwd=cwd)["context"]
    except ValueError:
        context = service.get_context()["context"]
    return f"{RULE}\n{context}"


class _TooLarge(Exception):
    pass


async def _read_body(request: Request) -> bytes:
    """Read the body while counting bytes, so chunked or lying requests cannot exceed the cap."""
    if int(request.headers.get("content-length") or 0) > _MAX_BODY:
        raise _TooLarge
    size, parts = 0, []
    async for chunk in request.stream():
        size += len(chunk)
        if size > _MAX_BODY:
            raise _TooLarge
        parts.append(chunk)
    return b"".join(parts)


def hook_handler(service: Service):
    registry = SessionRegistry(service.config.state_dir)

    async def handle(request: Request) -> Response:
        event = request.path_params["event"]
        if event not in _EVENTS:
            return JSONResponse({"error": "Unknown event"}, status_code=404)
        try:
            body = json.loads(await _read_body(request) or b"{}")
        except _TooLarge:
            return JSONResponse({"error": "Body too large"}, status_code=413)
        except ValueError:
            return JSONResponse({"error": "Invalid body"}, status_code=400)
        agent = body.get("agent") if isinstance(body, dict) else None
        if not isinstance(agent, str) or agent not in _AGENTS:
            return JSONResponse({"error": "Invalid body"}, status_code=400)
        if event != "session-start":
            return Response(status_code=204)
        cwd = body.get("cwd")
        cwd = cwd if isinstance(cwd, str) and Path(cwd).is_absolute() else None
        background = None
        if cwd and body.get("context_only") is not True:
            session_id = body.get("session_id")
            session_id = session_id if isinstance(session_id, str) else None
            background = BackgroundTask(
                registry.record, service.config, agent, session_id, cwd, datetime.now(UTC)
            )
        try:
            # The worker thread cannot be cancelled; on timeout the client simply gets nothing.
            work = asyncio.get_running_loop().run_in_executor(None, session_text, service, cwd)
            text = await asyncio.wait_for(work, BUDGET)
        except Exception:  # noqa: BLE001 - never leak a trace to the client
            return Response(status_code=204, background=background)
        return JSONResponse(shape(agent, text), background=background)

    return handle
