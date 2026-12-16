"""Agent configuration and owner access sessions. Saving never activates a call."""

import asyncio
import json

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from .auth import (OWNER_COOKIE, SAFE_HEADERS, owner_authenticated, owner_write_access,
                   require_agent_origin)
from .store import RegistryError, SESSION_SECONDS

MAX_JSON = 40_000


async def bounded_body(request, maximum):
    length = request.headers.get("content-length")
    if length is not None and (not length.isascii() or not length.isdecimal() or len(length) > 10):
        raise HTTPException(400, "Invalid request length.", headers=SAFE_HEADERS)
    if length is not None and int(length) > maximum:
        raise HTTPException(413, "This upload is too large.", headers=SAFE_HEADERS)
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > maximum:
            raise HTTPException(413, "This upload is too large.", headers=SAFE_HEADERS)
        data.extend(chunk)
    return bytes(data)


async def json_body(request):
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "Use application/json.", headers=SAFE_HEADERS)

    def pairs(items):
        value = {}
        for key, item in items:
            if key in value:
                raise ValueError
            value[key] = item
        return value

    def bad_constant(_):
        raise ValueError

    try:
        data = json.loads(await bounded_body(request, MAX_JSON), object_pairs_hook=pairs, parse_constant=bad_constant)
        if not isinstance(data, dict):
            raise ValueError
        return data
    except (ValueError, UnicodeError, RecursionError):
        raise HTTPException(400, "Enter a valid JSON object.", headers=SAFE_HEADERS) from None


def register_agent_routes(app, settings, registry):
    def enabled():
        return bool(getattr(settings, "agent_management_enabled", False) and registry and registry.enabled)

    def require_enabled():
        if not enabled():
            raise HTTPException(503, "Agent management is disabled or storage is not configured.", headers=SAFE_HEADERS)

    async def operation(method, *args, **kwargs):
        try:
            return await asyncio.to_thread(getattr(registry, method), *args, **kwargs)
        except RegistryError as exc:
            raise HTTPException(exc.status_code, str(exc), headers=SAFE_HEADERS) from None

    async def config(request, *, authenticated=None):
        authorized = enabled() and (await asyncio.to_thread(owner_authenticated, request, registry)
                                    if authenticated is None else authenticated)
        demo = enabled() and getattr(settings, "agent_demo_mode", False)
        result = {"authenticated": bool(authorized or demo), "demoMode": bool(demo),
                  "enabled": enabled(), "agents": [], "voices": [],
                  "manualEnabled": False,
                  "inboundEnabled": bool(getattr(settings, "operator_inbound_enabled", False)),
                  "automaticEnabled": False,
                  "capabilities": {"voiceCatalog": False, "voiceCloning": False}}
        if authorized or demo:
            result.update(await operation("snapshot"))
        return result

    @app.get("/api/agents/config")
    async def agent_config(request: Request):
        return JSONResponse(await config(request), headers=SAFE_HEADERS)

    @app.post("/api/agents/session")
    async def unlock(request: Request):
        require_enabled()
        require_agent_origin(request, settings)
        payload = await json_body(request)
        if set(payload) != {"code"}:
            raise HTTPException(400, "Enter your one-time owner access code.", headers=SAFE_HEADERS)
        token = await operation("consume_grant", payload["code"])
        response = JSONResponse(await config(request, authenticated=True), headers=SAFE_HEADERS)
        response.set_cookie(OWNER_COOKIE, token, max_age=SESSION_SECONDS, secure=True, httponly=True, samesite="strict", path="/")
        return response

    @app.delete("/api/agents/session")
    async def lock(request: Request):
        require_enabled()
        require_agent_origin(request, settings)
        await operation("revoke", request.cookies.get(OWNER_COOKIE))
        response = JSONResponse({"authenticated": False}, headers=SAFE_HEADERS)
        response.delete_cookie(OWNER_COOKIE, path="/", secure=True, httponly=True, samesite="strict")
        return response

    @app.put("/api/agents/{agent_id}")
    async def publish_agent(agent_id: str, request: Request):
        require_enabled()
        if getattr(settings, "agent_demo_mode", False):
            require_agent_origin(request, settings)
        else:
            await asyncio.to_thread(owner_write_access, request, registry, settings)
        snapshot = await operation("publish", agent_id, await json_body(request), require_revision=True)
        return JSONResponse(snapshot.to_dict(), headers=SAFE_HEADERS)

    return registry
