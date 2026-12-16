"""Signed Twilio calling, unanswered-call voicemail, and Twilio-native transcripts."""

import asyncio
import hashlib
import hmac
import json
import logging
import os
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket
from fastapi.responses import JSONResponse, RedirectResponse, Response
from twilio.twiml.voice_response import VoiceResponse

from config import Settings
from webhooks import require_sid, twilio_validator, valid_media_signature
from switchboard.service import SessionRejected, Switchboard
from media_capture import CaptureManager
from media_capture.playback import RecordingLibrary
from transcription import TranscriptionManager
from dashboard import register_dashboard
from workspace_store import WorkspaceStore
from workspace_auth import install_workspace_access
from postgres_store import register_workspace
from voicemail import VoicemailStore
from call_details import CallDetailsStore
from call_quality import CallQualityRecorder
from summaries import SummaryManager
from operator_service import OperatorRejected, OperatorSessions, register_operator_routes
from operator_service.browser_quality import register_browser_quality_routes
from agent_registry import (AgentRegistry, owner_authenticated, owner_write_access,
                            register_agent_routes)
from bridge_pipeline import BridgePipeline

logger = logging.getLogger("uvicorn.error")
MAX_GITHUB_BODY_BYTES = 1024 * 1024


def _say_kwargs(settings: Settings) -> dict:
    return {
        "voice": getattr(settings, "twilio_say_voice", "Polly.Joanna-Neural"),
        "language": getattr(settings, "twilio_say_language", "en-US"),
    }


def write_deploy_trigger(path: str, delivery_id: str) -> None:
    """Atomically notify the separate deploy worker without accepting deploy commands."""
    destination = Path(path)
    descriptor, temporary = tempfile.mkstemp(prefix=".deploy-trigger-", dir=destination.parent)
    try:
        # mkstemp creates a private 0600 file; replace preserves that mode.
        with os.fdopen(descriptor, "w", encoding="utf-8") as marker:
            json.dump({"received_at_ns": time.time_ns(), "delivery_id": delivery_id[:200]}, marker)
            marker.write("\n")
            marker.flush()
            os.fsync(marker.fileno())
        os.replace(temporary, destination)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def create_app(settings: Settings, gateway=None, summary_provider=None,
               operator_dialer=None) -> FastAPI:
    transcription = TranscriptionManager(settings)
    voicemails = VoicemailStore(settings)
    recordings = RecordingLibrary(settings)
    call_details = CallDetailsStore(settings.call_details_storage_dir)
    call_quality = CallQualityRecorder(settings)
    operator = OperatorSessions(settings)
    workspace_store = WorkspaceStore(settings.workspace_storage_dir,
                                     database_url=settings.database_url,
                                     workspace_id=settings.workspace_id)
    agent_registry = AgentRegistry(settings.workspace_storage_dir,
                                   database_url=settings.database_url,
                                   workspace_id=settings.workspace_id)

    async def call_ended(call_sid):
        await asyncio.to_thread(call_details.finish, call_sid)
        voicemails.finish(call_sid)
        transcription.finish(call_sid, "call-ended")
        await media_capture.finish(call_sid)

    switchboard = Switchboard(settings, gateway=gateway, on_end=call_ended)

    def provider_worker_active():
        if switchboard.draining:
            return False
        if not settings.deploy_commit:
            return True
        if not settings.deploy_trigger_path:
            return False
        try:
            record = json.loads((Path(settings.deploy_trigger_path).parent / "dev.json").read_text())["app"]
            return record["pid"] == os.getpid() and record.get("commit") == settings.deploy_commit
        except (OSError, ValueError, KeyError, TypeError):
            return False

    media_capture = CaptureManager(settings, observer=transcription)
    bridge_pipeline = BridgePipeline(settings, media_capture, transcription, call_details,
                                     voicemails, recordings, quality=call_quality)
    summaries = SummaryManager(
        settings, transcription, call_details,
        active_call_ids=lambda: ({sid for sid, session in switchboard.sessions.items() if session.phase != "ended"}
                                 | bridge_pipeline.active_call_ids),
        provider=summary_provider, can_run=provider_worker_active,
    )

    @asynccontextmanager
    async def lifespan(app):
        if settings.database_url:
            try:
                await asyncio.to_thread(register_workspace, settings.database_url,
                                        settings.workspace_id, settings.twilio_number)
            except Exception:
                logger.error("workspace_database_registration_unavailable")
        summaries.start()
        yield
        await summaries.close()
        await switchboard.close()
        for session in list(operator.sessions.values()):
            if session.active:
                await controller.end(session.id, "server-shutdown")
        await operator.close()
        await bridge_pipeline.close()
        await call_quality.close()
        await media_capture.close()
        await transcription.close()
        await voicemails.close()

    app = FastAPI(title="Phoney (Twilio-only)", docs_url=None, redoc_url=None,
                  openapi_url=None, redirect_slashes=False, lifespan=lifespan)
    app.state.switchboard = switchboard
    app.state.media_capture = media_capture
    app.state.transcription = transcription
    app.state.workspace_store = workspace_store
    app.state.agent_registry = agent_registry
    install_workspace_access(app, settings)
    app.state.bridge_pipeline = bridge_pipeline
    app.state.voicemails = voicemails
    app.state.recordings = recordings
    app.state.call_details = call_details
    app.state.call_quality = call_quality
    app.state.summaries = summaries
    register_dashboard(app, settings, transcription, voicemail_store=voicemails,
                       recording_library=recordings, call_details_store=call_details,
                       workspace_store=workspace_store)
    register_agent_routes(app, settings, agent_registry)

    def require_owner(request: Request):
        if request.method in {"GET", "HEAD"}:
            if not settings.agent_management_enabled or not owner_authenticated(request, agent_registry):
                raise HTTPException(403, "Unlock owner controls before using call controls.")
        else:
            owner_write_access(request, agent_registry, settings)
        return True

    def voice_trace(session, event, stamp, fields):
        call_quality.event(session.canonical_call_sid, event, stamp, **fields)

    controller = register_operator_routes(
        app, settings, operator, dialer=operator_dialer,
        registry=agent_registry if settings.agent_management_enabled else None,
        on_call_start=bridge_pipeline.start,
        on_call_end=bridge_pipeline.end,
        on_audio=bridge_pipeline.audio,
        on_native_audio=bridge_pipeline.native_audio,
        on_output_audio=bridge_pipeline.output,
        require_owner=require_owner,
        voicemail_store=voicemails,
        transcription_manager=transcription,
        on_trace=voice_trace,
    )
    bridge_pipeline.controller = controller
    browser_quality = register_browser_quality_routes(app, settings, operator, require_owner=require_owner)

    @app.get("/api/calls/{call_sid}/quality", dependencies=[Depends(require_owner)])
    async def quality_summary(call_sid: str):
        require_sid(call_sid)
        live_data = call_quality.snapshot_live(call_sid)
        voice_data, browser_data = await asyncio.gather(
            asyncio.sleep(0, result=live_data) if live_data is not None
            else asyncio.to_thread(call_quality.snapshot, call_sid),
            asyncio.to_thread(browser_quality.load, call_sid))
        if voice_data is None and browser_data is None:
            raise HTTPException(404, "Call quality diagnostics are unavailable")
        return JSONResponse({"call_sid": call_sid, "voice": voice_data, "browser": browser_data},
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/calls/{call_sid}/quality/{track}.wav", dependencies=[Depends(require_owner)])
    async def quality_audio(call_sid: str, track: str):
        require_sid(call_sid)
        content = await asyncio.to_thread(call_quality.read_audio, call_sid, track)
        if content is None:
            raise HTTPException(404, "Call quality audio is unavailable")
        return Response(content, media_type="audio/wav",
                        headers={"Cache-Control": "no-store",
                                 "Content-Disposition": f'attachment; filename="{track}.wav"'})

    validate_twilio = twilio_validator(settings)

    @app.get("/")
    async def home():
        return RedirectResponse("/dashboard#calls/recent", status_code=307,
                                headers={"Cache-Control": "no-store"})

    @app.get("/health")
    async def health():
        result = {
            "status": "ok",
            "service": "passive-operator",
            "build": 3,
            "telephony_provider": "twilio",
            "speech_provider": "twilio",
            "switchboard_ready": settings.switchboard_ready,
            "media_capture_enabled": settings.media_capture_enabled and settings.switchboard_ready,
            "transcription_enabled": settings.transcription_enabled,
            "voicemail_enabled": settings.voicemail_enabled and settings.switchboard_ready,
            "operator_enabled": settings.operator_ready,
            "browser_voice_enabled": settings.browser_voice_enabled,
            "llm_enabled": settings.llm_enabled,
        }
        if settings.deploy_commit:
            result["commit"] = settings.deploy_commit
        if settings.agent_management_enabled:
            result["agent_management_enabled"] = True
            result["inbound_operator_enabled"] = settings.operator_inbound_enabled
        if summaries.enabled:
            result["summaries_enabled"] = True
        return result

    async def validate_deploy_control(request: Request):
        if not settings.deploy_control_token:
            raise HTTPException(503, "Deployment control is not configured")
        expected = "Bearer " + settings.deploy_control_token
        if not hmac.compare_digest(request.headers.get("authorization", "").encode(),
                                   expected.encode()):
            raise HTTPException(403, "Invalid deployment control token")

    def deploy_state():
        return JSONResponse({
            "draining": switchboard.draining,
            "active_sessions": switchboard.active_count + operator.active_count,
            "pending_work": (
                switchboard.pending_count + media_capture.active_count
                + media_capture.pending_count + transcription.active_count
                + voicemails.active_count + summaries.active_count
                + operator.pending_count + bridge_pipeline.pending_count
            ),
        }, headers={"Cache-Control": "no-store"})

    @app.get("/internal/deploy", dependencies=[Depends(validate_deploy_control)])
    async def deploy_status():
        return deploy_state()

    @app.post("/internal/deploy", dependencies=[Depends(validate_deploy_control)])
    async def deploy_drain(request: Request):
        try:
            payload = await request.json()
        except ValueError:
            raise HTTPException(400, "Expected a draining boolean") from None
        if (not isinstance(payload, dict) or set(payload) != {"draining"}
                or not isinstance(payload["draining"], bool)):
            raise HTTPException(400, "Expected a draining boolean")
        await switchboard.set_draining(payload["draining"])
        await operator.set_draining(payload["draining"])
        return deploy_state()

    @app.post("/github/webhook")
    async def github_webhook(request: Request):
        if (not settings.github_webhook_secret or not settings.deploy_trigger_path
                or not settings.deploy_repository):
            raise HTTPException(503, "GitHub deployment webhook is not configured")
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_GITHUB_BODY_BYTES:
                raise HTTPException(413, "GitHub webhook body is too large")
            body.extend(chunk)
        expected = "sha256=" + hmac.new(
            settings.github_webhook_secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
        signature = request.headers.get("x-hub-signature-256", "")
        if not hmac.compare_digest(signature.encode("utf-8"), expected.encode("ascii")):
            raise HTTPException(403, "Invalid GitHub signature")
        try:
            payload = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            raise HTTPException(400, "Invalid GitHub JSON payload") from None
        if not isinstance(payload, dict):
            raise HTTPException(400, "GitHub payload must be an object")
        event = request.headers.get("x-github-event", "")
        if event == "ping":
            return {"status": "ok", "event": "ping"}
        if event != "push":
            return JSONResponse({"status": "ignored", "reason": "event"}, status_code=202)
        repository = payload.get("repository")
        accepted_repositories = {settings.deploy_repository}
        project_names = {"jimmmmmmmmmmmy/fictional-rotary-phone", "jimmmmmmmmmmmy/Phoney"}
        if settings.deploy_repository in project_names:
            accepted_repositories.update(project_names)
        if not isinstance(repository, dict) or repository.get("full_name") not in accepted_repositories:
            return JSONResponse({"status": "ignored", "reason": "repository"}, status_code=202)
        if payload.get("ref") != "refs/heads/main":
            return JSONResponse({"status": "ignored", "reason": "branch"}, status_code=202)
        if payload.get("deleted", False):
            return JSONResponse({"status": "ignored", "reason": "deleted"}, status_code=202)
        try:
            write_deploy_trigger(settings.deploy_trigger_path,
                                 request.headers.get("x-github-delivery", ""))
        except OSError:
            logger.error("GitHub deployment trigger could not be written")
            raise HTTPException(503, "Deployment trigger is unavailable") from None
        return JSONResponse({"status": "accepted"}, status_code=202)

    @app.post("/voice")
    async def voice(form=Depends(validate_twilio)):
        call_sid = require_sid(form.get("CallSid"))
        response = VoiceResponse()
        say_opts = _say_kwargs(settings)
        if settings.operator_inbound_enabled:
            if form.get("To") != settings.twilio_number:
                raise HTTPException(400, "Unexpected destination")
            try:
                session = await controller.start_inbound(
                    call_sid, str(form.get("From", "")), str(form.get("CallToken", "")))
            except OperatorRejected:
                response.say("The team is unavailable right now. Please try again later.", **say_opts)
                response.hangup()
                return Response(str(response), media_type="application/xml")
            return Response(controller.inbound_twiml(session), media_type="application/xml")
        if settings.switchboard_ready:
            if form.get("To") != settings.twilio_number:
                raise HTTPException(400, "Unexpected destination")
            try:
                session = await switchboard.start(
                    call_sid, str(form.get("From", "")), str(form.get("CallToken", "")))
            except SessionRejected:
                response.say("The team is unavailable right now. Please try again later.", **say_opts)
                response.hangup()
                return Response(str(response), media_type="application/xml")
            await asyncio.to_thread(call_details.start, call_sid, str(form.get("From", "")))
            if session.phase == "ended":
                response.hangup()
                return Response(str(response), media_type="application/xml")
            if session.phase == "voicemail":
                response.redirect(settings.public_base_url + f"/voicemail/{call_sid}", method="POST")
                return Response(str(response), media_type="application/xml")
            response.say(settings.greeting_name, **say_opts)
            capture_ticket = None
            if settings.media_capture_enabled:
                try:
                    capture_ticket = media_capture.reserve(call_sid)
                except (ValueError, RuntimeError, OSError) as exc:
                    logger.error("capture_reservation_failed type=%s", type(exc).__name__)
            if capture_ticket is not None and settings.transcription_enabled:
                response.say("This call records and transcribes audio.", **say_opts)
            elif capture_ticket is not None:
                response.say("This call records audio.", **say_opts)
            elif settings.transcription_enabled:
                response.say("This call transcribes audio.", **say_opts)
            if capture_ticket is not None:
                stream = response.start().stream(
                    url=settings.public_base_url.replace("https://", "wss://", 1)
                    + f"/media/{call_sid}/",
                    name=capture_ticket.stream_name,
                    track="both_tracks",
                    status_callback=settings.public_base_url + f"/media/status/{call_sid}",
                    status_callback_method="POST",
                )
                stream.parameter(name="token", value=capture_ticket.token)
            if settings.transcription_enabled:
                transcription.start(call_sid)
                response.start().transcription(
                    status_callback_url=settings.public_base_url + f"/transcription/events/{call_sid}",
                    track="both_tracks",
                    partial_results=True,
                    transcription_engine=settings.twilio_transcription_engine,
                    language_code=settings.twilio_transcription_language,
                )
            dial = response.dial(
                action=settings.public_base_url + f"/conference/finished/{call_sid}",
                method="POST",
            )
            dial.conference(
                session.conference_name,
                participant_label="caller",
                start_conference_on_enter=False,
                end_conference_on_exit=True,
                beep=False,
                max_participants=2,
                status_callback=settings.public_base_url + f"/conference/events/{call_sid}",
                status_callback_method="POST",
                status_callback_event="start end join leave",
            )
            return Response(str(response), media_type="application/xml")
        logger.info("unconfigured_voice call_sid=%s", call_sid)
        response.say(settings.greeting_name, **say_opts)
        response.hangup()
        return Response(str(response), media_type="application/xml")

    @app.websocket("/media/{parent_call_sid}/")
    async def media_socket(websocket: WebSocket, parent_call_sid: str):
        try:
            require_sid(parent_call_sid)
        except HTTPException:
            await websocket.close(code=1008)
            return
        session = switchboard.sessions.get(parent_call_sid)
        if (not settings.media_capture_enabled or not session or session.phase == "ended"
                or not valid_media_signature(settings, websocket)):
            logger.warning("media_handshake_rejected call_sid=%s", parent_call_sid)
            await websocket.close(code=1008)
            return
        await media_capture.handle(websocket, parent_call_sid)

    @app.post("/media/status/{parent_call_sid}")
    async def media_status(parent_call_sid: str, form=Depends(validate_twilio)):
        require_sid(parent_call_sid)
        if require_sid(form.get("CallSid")) != parent_call_sid:
            raise HTTPException(400, "Stream callback does not match the call")
        stream_sid = require_sid(form.get("StreamSid"), "MZ")
        event = str(form.get("StreamEvent", ""))
        if event not in {"stream-started", "stream-stopped", "stream-error"}:
            raise HTTPException(400, "Unknown stream event")
        if not form.get("StreamName"):
            raise HTTPException(400, "Missing stream name")
        media_capture.mark_status(parent_call_sid, stream_sid, event,
                                  stream_name=str(form.get("StreamName", "")),
                                  error="twilio_stream_error" if form.get("StreamError") else None)
        return Response(status_code=204)

    @app.post("/transcription/events/{parent_call_sid}")
    async def transcription_events(parent_call_sid: str, form=Depends(validate_twilio)):
        require_sid(parent_call_sid)
        if require_sid(form.get("CallSid")) != parent_call_sid:
            raise HTTPException(400, "Transcription callback does not match the call")
        if not settings.transcription_enabled:
            return Response(status_code=204)
        try:
            transcription.handle_twilio_event(parent_call_sid, form)
        except ValueError:
            raise HTTPException(400, "Invalid transcription event") from None
        return Response(status_code=204)

    @app.post("/conference/events/{parent_call_sid}")
    async def conference_events(parent_call_sid: str, form=Depends(validate_twilio)):
        require_sid(parent_call_sid)
        require_sid(form.get("ConferenceSid"), "CF")
        if form.get("StatusCallbackEvent") in {"participant-join", "participant-leave"}:
            require_sid(form.get("CallSid"))
        try:
            await switchboard.conference_event(parent_call_sid, form)
        except ValueError:
            raise HTTPException(400, "Conference callback does not match the session") from None
        return Response(status_code=204)

    @app.post("/calls/status/{parent_call_sid}")
    async def call_status(parent_call_sid: str, form=Depends(validate_twilio)):
        require_sid(parent_call_sid)
        require_sid(form.get("CallSid"))
        try:
            await switchboard.call_status(parent_call_sid, form)
        except ValueError:
            raise HTTPException(400, "Call callback does not match the session") from None
        return Response(status_code=204)

    @app.post("/conference/finished/{parent_call_sid}")
    async def conference_finished(parent_call_sid: str, form=Depends(validate_twilio)):
        require_sid(parent_call_sid)
        if require_sid(form.get("CallSid")) != parent_call_sid:
            raise HTTPException(400, "Call callback does not match the session")
        session = switchboard.sessions.get(parent_call_sid)
        if session and session.phase == "voicemail":
            await switchboard.finished(parent_call_sid)
            response = VoiceResponse()
            response.redirect(settings.public_base_url + f"/voicemail/{parent_call_sid}", method="POST")
            return Response(str(response), media_type="application/xml")
        await switchboard.finished(parent_call_sid)
        response = VoiceResponse()
        response.hangup()
        return Response(str(response), media_type="application/xml")

    @app.post("/voicemail/{parent_call_sid}")
    async def voicemail_start(parent_call_sid: str, form=Depends(validate_twilio)):
        require_sid(parent_call_sid)
        if require_sid(form.get("CallSid")) != parent_call_sid:
            raise HTTPException(400, "Voicemail callback does not match the call")
        response = VoiceResponse()
        if not await switchboard.voicemail_started(parent_call_sid):
            response.hangup()
            return Response(str(response), media_type="application/xml")
        session = switchboard.sessions[parent_call_sid]
        if not voicemails.start(parent_call_sid, session.voicemail_reason):
            await switchboard.voicemail_finished(parent_call_sid, "voicemail_unavailable")
            response.hangup()
            return Response(str(response), media_type="application/xml")
        notice = "recorded and transcribed" if settings.transcription_enabled else "recorded"
        response.say(
            f"You've reached {settings.greeting_name}. No one is available to answer. "
            f"Your message will be {notice}. After the beep, please leave your name, "
            "callback number, and message. Press pound when you are finished.",
            **_say_kwargs(settings),
        )
        record_kwargs = {
            "action": settings.public_base_url + f"/voicemail/finished/{parent_call_sid}",
            "method": "POST",
            "max_length": settings.voicemail_max_seconds,
            "timeout": 5,
            "finish_on_key": "#",
            "play_beep": True,
            "trim": "do-not-trim",
            "transcribe": bool(settings.transcription_enabled),
            "recording_status_callback": settings.public_base_url + f"/voicemail/recording/{parent_call_sid}",
            "recording_status_callback_method": "POST",
            "recording_status_callback_event": "in-progress completed absent",
        }
        if settings.transcription_enabled:
            record_kwargs["transcribe_callback"] = (
                settings.public_base_url + f"/voicemail/transcription/{parent_call_sid}"
            )
        response.record(**record_kwargs)
        return Response(str(response), media_type="application/xml")

    @app.post("/voicemail/finished/{parent_call_sid}")
    async def voicemail_finished(parent_call_sid: str, form=Depends(validate_twilio)):
        require_sid(parent_call_sid)
        if require_sid(form.get("CallSid")) != parent_call_sid:
            raise HTTPException(400, "Voicemail callback does not match the call")
        voicemails.finish(parent_call_sid)
        await switchboard.voicemail_finished(parent_call_sid)
        response = VoiceResponse()
        response.hangup()
        return Response(str(response), media_type="application/xml")

    @app.post("/voicemail/recording/{parent_call_sid}")
    async def voicemail_recording(parent_call_sid: str, form=Depends(validate_twilio)):
        require_sid(parent_call_sid)
        if require_sid(form.get("CallSid")) != parent_call_sid:
            raise HTTPException(400, "Recording callback does not match the call")
        recording_sid = require_sid(form.get("RecordingSid"), "RE")
        if form.get("RecordingSource", "RecordVerb") != "RecordVerb":
            raise HTTPException(400, "Unexpected recording source")
        status = str(form.get("RecordingStatus", ""))
        raw_duration = str(form.get("RecordingDuration", ""))
        if raw_duration and (not raw_duration.isascii() or not raw_duration.isdecimal() or len(raw_duration) > 4):
            raise HTTPException(400, "Invalid recording duration")
        duration = int(raw_duration) if raw_duration else None
        await voicemails.restore(parent_call_sid)
        if not voicemails.recording(parent_call_sid, recording_sid, status, duration):
            raise HTTPException(400, "Unknown or mismatched voicemail recording")
        if status in {"completed", "absent", "failed"}:
            reason = {"completed": "voicemail_recorded", "absent": "voicemail_absent", "failed": "voicemail_failed"}[status]
            await switchboard.voicemail_finished(parent_call_sid, reason)
        return Response(status_code=204)

    @app.post("/voicemail/transcription/{parent_call_sid}")
    async def voicemail_transcription(parent_call_sid: str, form=Depends(validate_twilio)):
        require_sid(parent_call_sid)
        if require_sid(form.get("CallSid")) != parent_call_sid:
            raise HTTPException(400, "Transcription callback does not match the call")
        transcription_sid = require_sid(form.get("TranscriptionSid"), "TR")
        status = str(form.get("TranscriptionStatus", "")).strip().lower()
        if status not in {"completed", "failed"}:
            raise HTTPException(400, "Unexpected voicemail transcription status")
        if settings.transcription_enabled:
            try:
                transcription.record_voicemail_transcript(
                    parent_call_sid,
                    text=str(form.get("TranscriptionText", "")),
                    status=status,
                    transcription_sid=transcription_sid,
                    recording_sid=str(form.get("RecordingSid", "")),
                )
            except ValueError:
                raise HTTPException(400, "Invalid voicemail transcription callback") from None
        return Response(status_code=204)

    @app.post("/status")
    async def status(form=Depends(validate_twilio)):
        call_sid = require_sid(form.get("CallSid"))
        call_status = str(form.get("CallStatus", "unknown"))
        if call_status not in {"queued", "initiated", "ringing", "in-progress", "completed",
                               "busy", "failed", "no-answer", "canceled"}:
            call_status = "unknown"
        if call_status in {"completed", "busy", "failed", "no-answer", "canceled"}:
            raw_duration = str(form.get("CallDuration", ""))
            duration = (int(raw_duration) if raw_duration.isascii() and raw_duration.isdecimal()
                        and len(raw_duration) <= 6 else None)
            inbound = next((item for item in operator.sessions.values()
                            if item.direction == "inbound" and item.canonical_call_sid == call_sid), None)
            if inbound is not None:
                result = await operator.record_status(inbound.id, "remote", call_sid,
                                                      call_status, duration=duration)
                if result["action"] == "terminal":
                    await controller.end(inbound.id, "remote-" + result["reason"])
                await asyncio.to_thread(call_details.finish, call_sid, duration_seconds=duration)
                return Response(status_code=204)
            session = switchboard.sessions.get(form["CallSid"])
            if session and session.phase == "voicemail":
                await switchboard.voicemail_finished(form["CallSid"], "voicemail_hangup")
            else:
                await switchboard.finished(form["CallSid"])
            await asyncio.to_thread(call_details.finish, form["CallSid"], duration_seconds=duration)
        logger.info("call_status call_sid=%s status=%s", form["CallSid"], call_status)
        return Response(status_code=204)

    return app
