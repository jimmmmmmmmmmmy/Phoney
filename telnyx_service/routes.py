"""Authenticated Voice API webhooks and token-bound L16 media routes."""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import logging
from datetime import datetime

from fastapi import HTTPException, Request, WebSocket
from fastapi.responses import Response

from operator_service.sessions import OWNER, REMOTE, OperatorRejected

from .gateway import E164, ROLES, TERMINAL, parse_plan, restore_plan, virtual_sid
from .media import TelnyxMediaSocket
from .security import EventDeduplicator, MAX_WEBHOOK_BYTES, verify_webhook

log = logging.getLogger("uvicorn.error")


def _duration(payload):
    raw = payload.get("call_duration")
    if type(raw) is int and 0 <= raw <= 999999:
        return raw
    try:
        start = datetime.fromisoformat(payload["start_time"].replace("Z", "+00:00"))
        end = datetime.fromisoformat(payload["end_time"].replace("Z", "+00:00"))
        duration = int((end - start).total_seconds())
        return duration if 0 <= duration <= 999999 else None
    except (KeyError, ValueError, TypeError, AttributeError):
        return None


def _hangup_status(payload):
    cause = payload.get("hangup_cause", "")
    if cause in {"user_busy", "busy"}:
        return "busy"
    if cause in {"no_answer", "timeout", "no_user_response"}:
        return "no-answer"
    if cause in {"normal_clearing", "time_limit", "originator_cancel", ""}:
        return "completed" if cause != "originator_cancel" else "canceled"
    return "failed"


async def _apply_status(call, status, store, controller, *, duration=None):
    if call.plan is None:
        return
    session_id, role = call.plan.session_id, call.plan.role
    session = store.find(session_id)
    if session is None or getattr(session, "provider", "twilio") != "telnyx":
        return
    result = await store.record_status(session_id, role, call.sid, status, duration=duration)
    if result["action"] == "terminal":
        if role == OWNER and await controller._begin_voicemail(session_id, result["reason"]):
            return
        await controller.end(session_id, f"{role}-{result['reason']}")
    elif result["action"] == "retired" and status not in TERMINAL:
        store.spawn(controller._retire_voicemail_owner(call.sid))


async def _recover_stream(call, settings, store, controller, gateway):
    from operator_service.routes import leg_twiml
    try:
        await asyncio.sleep(8)
        if call.plan is None or call.status != "in-progress":
            return
        session = store.find(call.plan.session_id)
        if session is None or not session.active or session.voicemail_fallback:
            return
        role = call.plan.role
        if session.legs[role].attached:
            return
        status = await gateway.read_status(call.sid)
        if status["status"] in TERMINAL:
            call.status = status["status"]
            await _apply_status(call, call.status, store, controller, duration=status["duration_seconds"])
            return
        leg = await store.rotate_token(session.id, role)
        await gateway.replace_twiml(call.sid, leg_twiml(settings.public_base_url,
            session.id, role, leg.generation, leg.token))
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning("telnyx_reconnect_failed type=%s", type(exc).__name__)
        if call.plan is not None:
            await controller.end(call.plan.session_id, "telnyx-reconnect-unavailable")
    finally:
        call.recovery = None


def _queue_recovery(call, settings, store, controller, gateway):
    if call.recovery is None or call.recovery.done():
        call.recovery = store.spawn(_recover_stream(call, settings, store, controller, gateway))


async def handle_event(event, settings, store, controller, gateway):
    """Correlate signed events even when a webhook beats the dial response."""
    kind, payload = event["event_type"], event["payload"]
    connection_id = payload.get("connection_id")
    if connection_id is not None and str(connection_id) != settings.telnyx_connection_id:
        return
    control = payload.get("call_control_id")
    call = next((c for c in gateway.calls.values() if c.control_id == control), None)
    if call is None and payload.get("call_leg_id"):
        call = gateway.calls.get(virtual_sid(payload["call_leg_id"]))
        if call is not None and control is not None and control != call.control_id:
            raise ValueError("Conflicting Telnyx event identifiers")
    if call is None and payload.get("call_leg_id"):
        plan = restore_plan(payload.get("client_state"), settings.public_base_url)
        incoming = (payload.get("direction") == "incoming"
                    and payload.get("to") == settings.telnyx_number
                    and isinstance(payload.get("from"), str) and E164.fullmatch(payload["from"]))
        if plan is None and not incoming:
            return
        call = gateway.bind(payload, plan)
    if call is None:
        return
    async with call.lock:
        if kind in {"call.recording.saved", "call.recording.error"} and call.recording:
            from .recordings import preserve_recording
            recording_sid = virtual_sid(call.leg_id, "RE")
            status = "failed"
            voicemail_store = getattr(controller, "voicemails", None)
            if kind == "call.recording.saved":
                try:
                    recording_sid = await preserve_recording(settings, call, payload, transport=gateway.transport)
                    status = "completed"
                except Exception as exc:
                    log.warning("telnyx_recording_preserve_failed type=%s", type(exc).__name__)
            duration = _duration({"start_time": payload.get("recording_started_at"),
                                  "end_time": payload.get("recording_ended_at")})
            if voicemail_store is not None:
                voicemail_store.recording(call.sid, recording_sid, status, duration)
                voicemail_store.finish(call.sid)
            call.recording = False
            call.waiting = ""
            if call.plan is not None and store.find(call.plan.session_id):
                await controller.end(call.plan.session_id, "voicemail-recording-" + status)
            return
        if kind == "call.hangup":
            if call.status in TERMINAL:
                return
            call.status, call.duration = _hangup_status(payload), _duration(payload)
            if call.recovery is not None:
                call.recovery.cancel()
            await _apply_status(call, call.status, store, controller, duration=call.duration)
            return
        if call.status in TERMINAL:
            return
        if call.plan is None and kind in {"call.initiated", "call.answered"}:
            if not getattr(settings, "operator_inbound_enabled", False):
                await gateway.end_call(call.sid)
                return
            try:
                session = await controller.start_inbound(call.sid, payload["from"], provider="telnyx")
            except OperatorRejected:
                await gateway.end_call(call.sid)
                return
            call.plan = parse_plan(controller.inbound_twiml(session), settings.public_base_url)
            if kind != "call.answered":
                await gateway.answer(call.sid)
        plan = call.plan
        session = store.find(plan.session_id) if plan else None
        if session is None or getattr(session, "provider", "twilio") != "telnyx":
            return
        if not session.active:
            await gateway.end_call(call.sid)
            return
        if kind == "call.dtmf.received" and call.recording and payload.get("digit") == "#":
            await gateway._action(call, "record_stop")
            return
        if kind == "call.initiated":
            # Status rank handles delayed initiated/ringing events safely.
            await _apply_status(call, "ringing" if payload.get("state") == "ringing" else "initiated",
                                store, controller)
        elif kind == "call.answered":
            call.status = "in-progress"
            await _apply_status(call, "in-progress", store, controller)
            if await store.record_telephone_audio(session.id, plan.role, call.sid,
                    payload.get("codec"), payload.get("sampling_rate")):
                # The first stream starts private diagnostics. Earlier answer
                # evidence is flushed by _notify_started instead of being lost.
                if session.id in controller._started:
                    controller.trace(session.id, "telephone-audio-negotiated",
                        provider="telnyx", role=plan.role,
                        **session.legs[plan.role].telephone_audio)
            await gateway.advance(call)
        elif kind == call.waiting:
            state = payload.get("client_state")
            if state:
                try:
                    completion = json.loads(base64.b64decode(state, validate=True))
                    if (completion.get("revision") != call.revision
                            or completion.get("step") != call.next_action - 1):
                        return
                except (ValueError, TypeError, AttributeError):
                    return
            call.waiting = ""
            if kind == "call.gather.ended" and plan.role == OWNER:
                digits = payload.get("digits", "")
                if isinstance(digits, str) and len(digits) <= 128:
                    await store.mark_owner_prompt(plan.session_id)
                    for digit in digits:
                        if digit in "0123456789*#":
                            await controller.dtmf(plan.session_id, digit)
            await gateway.advance(call)
        elif kind == "call.dtmf.received" and plan.role == OWNER:
            digit = payload.get("digit")
            if isinstance(digit, str) and len(digit) == 1 and digit in "0123456789*#":
                await controller.dtmf(plan.session_id, digit)
        elif kind == "streaming.started":
            call.stream_active = True
        elif kind in {"streaming.stopped", "streaming.failed"}:
            call.stream_active = False
            if call.expected_stops:
                call.expected_stops -= 1
                return
            _queue_recovery(call, settings, store, controller, gateway)


def register_telnyx_routes(app, settings, store, controller, gateway):
    deduplicator = EventDeduplicator()
    gateway.events = deduplicator

    async def run_event(event):
        try:
            await handle_event(event, settings, store, controller, gateway)
        except Exception as exc:
            # Never log provider payloads, URLs with media tokens, or API keys.
            log.error("telnyx_event_failed type=%s", type(exc).__name__)
            payload = event.get("payload", {})
            call = next((c for c in gateway.calls.values()
                         if c.control_id == payload.get("call_control_id")), None)
            if call and call.plan and store.find(call.plan.session_id):
                await controller.end(call.plan.session_id, "telnyx-control-unavailable")

    @app.post("/telnyx/events")
    async def telnyx_events(request: Request):
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > MAX_WEBHOOK_BYTES:
                raise HTTPException(413, "Telnyx event too large")
        raw = bytes(body)
        if not verify_webhook(raw, request.headers.get("telnyx-timestamp", ""),
                request.headers.get("telnyx-signature-ed25519", ""), settings.telnyx_public_key):
            raise HTTPException(403, "Invalid Telnyx signature")
        try:
            envelope = json.loads(raw)
            event = envelope.get("data") if isinstance(envelope, dict) else None
            if (not isinstance(event, dict) or not isinstance(event.get("payload"), dict)
                    or not isinstance(event.get("event_type"), str)
                    or len(event["event_type"]) > 100):
                raise ValueError("Invalid event")
            # Retry metadata and JSON whitespace can change between deliveries;
            # the signed event's actual data must retain the same identity.
            canonical = json.dumps(event, sort_keys=True, separators=(",", ":")).encode()
            first = deduplicator.claim(event.get("id"), canonical)
        except (ValueError, TypeError):
            raise HTTPException(400, "Invalid Telnyx event") from None
        if first:
            store.spawn(run_event(event))
        return Response(status_code=204)

    @app.websocket("/telnyx-media/{session_id}/{role}/")
    async def telnyx_media(websocket: WebSocket, session_id: str, role: str):
        session = store.find(session_id)
        if (session is None or not session.active or role not in ROLES
                or getattr(session, "provider", "twilio") != "telnyx"):
            await websocket.close(code=1008)
            return
        leg = session.legs[role]
        token, generation = websocket.query_params.get("token", ""), websocket.query_params.get("generation", "")
        if (not token or not token.isascii() or len(token) > 128
                or not hmac.compare_digest(token, leg.token) or generation != str(leg.generation)
                or leg.attached or leg.ended):
            await websocket.close(code=1008)
            return
        try:
            call = gateway.get(leg.call_sid)
        except ValueError:
            await websocket.close(code=1008)
            return
        adapter = TelnyxMediaSocket(websocket, settings, call, generation=generation, token=token)
        await controller.router(session_id).serve(adapter, role, store)
        if (session.active and call.status == "in-progress" and not session.voicemail_fallback
                and not leg.attached):
            _queue_recovery(call, settings, store, controller, gateway)
