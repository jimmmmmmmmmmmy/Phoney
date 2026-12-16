"""Authenticated Twilio call-start API, leg TwiML, and the operator controller.

Routes stay thin: each one validates a Twilio signature or the admin bearer
token and then delegates to ``OperatorSessions`` (state) and ``CallRouter``
(audio). The controller is the only place that dials, and every network call it
starts is a tracked task so deployment draining can wait for it.

The owner-first callback needs no conference: each phone gets its own inline
``<Connect><Stream>`` and Python joins the two audio directions. Optional native
Twilio conferences and Browser Voice SDK calls are layered via
``NativeConferenceMixin``.
"""

from __future__ import annotations

import asyncio
import hmac
import inspect
import json
import logging
import threading
import time
from urllib.parse import urlsplit

import httpx
from agent_registry.auth import SAFE_HEADERS, owner_authenticated, require_agent_origin
from caller_id import forwarding_identity

from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket
from fastapi.responses import JSONResponse, Response
from twilio.base.exceptions import TwilioRestException
from twilio.http.http_client import TwilioHttpClient
from twilio.rest import Client
from twilio.twiml.voice_response import VoiceResponse

from webhooks import require_sid, twilio_validator, valid_media_signature

from .audio import CallRouter
from .browser_voice import browser_voice_token
from .conference_gateway import NativeConferenceGatewayMixin
from .controls import DIGITS, HASH, PROFILE, RELEASE, REPORTED, Command, Keypad
from .native_conference import NativeConferenceMixin, register_native_routes
from .sessions import (AGENT, CALL_SID, CONNECTED, HUMAN, OWNER, OWNER_PROMPT, REMOTE, ROLES,
                       OperatorRejected, OperatorSession, OperatorSessions)

log = logging.getLogger("uvicorn.error")

TERMINAL_STATUSES = frozenset({"completed", "busy", "no-answer", "failed", "canceled"})
RING_TIMEOUT_SECONDS = 25
DISCONNECT_STATUS_DELAYS = (5.0, 15.0, 30.0, 60.0)
STATUS_FETCH_SECONDS = 12.0
RECONNECT_PAUSE_SECONDS = 8
ACCEPT_DIGIT = "1"
ACCEPT_PROMPT = "Press 1 to connect."


async def _maybe_await(value):
    return await value if inspect.isawaitable(value) else value


def _say_kwargs(settings=None) -> dict:
    return {
        "voice": getattr(settings, "twilio_say_voice", "Polly.Joanna-Neural"),
        "language": getattr(settings, "twilio_say_language", "en-US"),
    }


def leg_twiml(public_base: str, session_id: str, role: str, generation: int, token: str,
              *, digits: str | None = None, prompt: str | None = None, settings=None,
              transcription_call_sid: str = "") -> str:
    """Inline stream TwiML for one leg, with a recovery redirect when it ends."""
    response = VoiceResponse()
    if prompt:
        response.say(prompt, **_say_kwargs(settings))
    if digits is not None:
        response.play(digits=digits)
    if (role == REMOTE and transcription_call_sid
            and getattr(settings, "transcription_enabled", False)):
        response.start().transcription(
            status_callback_url=public_base + f"/transcription/events/{transcription_call_sid}",
            track="both_tracks",
            partial_results=True,
            transcription_engine=getattr(settings, "twilio_transcription_engine", "google"),
            language_code=getattr(settings, "twilio_transcription_language", "en-US"),
        )
    stream = response.connect().stream(
        url=public_base.replace("https://", "wss://", 1) + f"/media/{session_id}/{role}/")
    stream.parameter(name="generation", value=str(generation))
    stream.parameter(name="token", value=token)
    response.pause(length=RECONNECT_PAUSE_SECONDS)
    response.redirect(public_base + f"/twilio/reconnect/{session_id}/{role}"
                      + "#rc=2&rp=ct,5xx&tt=15000", method="POST")
    return str(response)


def voicemail_recording_twiml(settings, call_sid):
    """Twilio-native voicemail prompt and <Record> on the existing caller leg."""
    response = VoiceResponse()
    response.say(
        "Please leave your name, callback number, and message after the beep. "
        "Press pound when you are finished.",
        **_say_kwargs(settings),
    )
    record_kwargs = {
        "action": settings.public_base_url + f"/twilio/voicemail/finished/{call_sid}",
        "method": "POST",
        "max_length": settings.voicemail_max_seconds,
        "timeout": 5,
        "finish_on_key": "#",
        "play_beep": True,
        "trim": "do-not-trim",
        "transcribe": bool(getattr(settings, "transcription_enabled", False)),
        "recording_status_callback": settings.public_base_url + f"/twilio/voicemail/recording/{call_sid}",
        "recording_status_callback_method": "POST",
        "recording_status_callback_event": "in-progress completed absent",
    }
    if record_kwargs["transcribe"]:
        record_kwargs["transcribe_callback"] = (
            settings.public_base_url + f"/twilio/voicemail/transcription/{call_sid}"
        )
    response.record(**record_kwargs)
    response.hangup()
    return str(response)


def voicemail_closing_twiml(settings=None):
    """Close after captured caller speech without asking for the message again."""
    response = VoiceResponse()
    response.say(
        "Thank you for your message. Goodbye.",
        **_say_kwargs(settings),
    )
    response.hangup()
    return str(response)


class TwilioLegs(NativeConferenceGatewayMixin):
    """Bounded async facade over the blocking Twilio REST SDK for call legs."""

    def __init__(self, settings):
        self.settings = settings
        self._local = threading.local()

    def _client(self):
        if not hasattr(self._local, "client"):
            key = self.settings.api_key or self.settings.account_sid
            secret = self.settings.api_secret or self.settings.auth_token
            self._local.client = Client(
                key, secret, account_sid=self.settings.account_sid,
                http_client=TwilioHttpClient(timeout=10, max_retries=0),
            )
        return self._local.client

    async def create_leg(self, *, to: str, twiml: str, status_callback: str,
                         caller_number: str = "", call_token: str = "") -> str:
        def create():
            return self._client().calls.create(
                to=to,
                **forwarding_identity(self.settings.twilio_number, caller_number, call_token),
                twiml=twiml,
                timeout=RING_TIMEOUT_SECONDS,
                time_limit=int(self.settings.max_call_seconds),
                status_callback=status_callback,
                status_callback_method="POST",
                status_callback_event=["initiated", "ringing", "answered", "completed"],
            ).sid

        return await asyncio.to_thread(create)

    async def end_call(self, call_sid: str):
        def end():
            call = self._client().calls(call_sid)
            try:
                status = call.fetch().status
                if status in TERMINAL_STATUSES:
                    return
                if status in {"queued", "initiated", "ringing"}:
                    try:
                        call.update(status="canceled")
                        return
                    except TwilioRestException as exc:
                        if exc.code != 21220:
                            raise
                call.update(status="completed")
            except TwilioRestException as exc:
                if exc.status != 404:
                    raise

        await asyncio.to_thread(end)

    async def replace_twiml(self, call_sid: str, twiml: str):
        """Replace a live call's TwiML (for example to enter native voicemail)."""
        await asyncio.to_thread(lambda: self._client().calls(call_sid).update(twiml=twiml))

    async def recording_audio(self, recording_sid: str):
        """Fetch one validated private Record asset; never follow callback URLs."""
        require_sid(recording_sid, "RE")
        account = self.settings.account_sid
        key = self.settings.api_key or account
        secret = self.settings.api_secret or self.settings.auth_token
        url = f"https://api.twilio.com/2010-04-01/Accounts/{account}/Recordings/{recording_sid}.wav"
        maximum = (self.settings.voicemail_max_seconds + 5) * 32000 + 65536
        async with httpx.AsyncClient(auth=(key, secret), timeout=15, follow_redirects=False) as http:
            async with http.stream("GET", url) as response:
                response.raise_for_status()
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > maximum:
                        raise ValueError("Voicemail recording too large")
        if len(data) < 44 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
            raise ValueError("Invalid voicemail audio")
        return bytes(data)

    async def read_status(self, call_sid: str) -> dict:
        """Read Twilio call state without changing a call when callbacks were lost."""
        def fetch():
            call = self._client().calls(call_sid).fetch()
            raw = str(call.duration or "")
            duration = (int(raw) if raw.isascii() and raw.isdecimal() and len(raw) <= 6
                        else None)
            return {"status": call.status, "duration_seconds": duration}

        return await asyncio.to_thread(fetch)


class RelayOperatorController:
    """Owns the Twilio legs, the per-session router, and the phase deadlines."""

    def __init__(self, settings, store: OperatorSessions, dialer=None, *,
                 keypad_factory=Keypad, registry=None,
                 on_call_start=None, on_call_end=None,
                 on_audio=None, on_native_audio=None, on_output_audio=None,
                 voicemail_store=None, on_trace=None):
        self.settings = settings
        self.store = store
        self.dialer = dialer if dialer is not None else TwilioLegs(settings)
        self.registry = registry
        self.call_start_callback, self.call_end_callback = on_call_start, on_call_end
        self.audio_callback, self.output_callback = on_audio, on_output_audio
        self.native_audio_callback = on_native_audio
        self.trace_callback = on_trace
        self.voicemails = voicemail_store
        self._started = set()
        self._mark_waiters = {}
        self._takeover_requests = {}
        self._output_clocks = {}
        self._disconnect_checks: dict[tuple[str, str], asyncio.Task] = {}
        self.voice_id = ""
        self.keypad_factory = keypad_factory
        self.keypads: dict[str, Keypad] = {}
        self.keys: dict[str, asyncio.Task] = {}
        self.routers: dict[str, CallRouter] = {}
        self.audio_sink = None
        self.digit_sender = None
        store.on_timeout = self.on_timeout
        store.on_end = self._on_session_end

    # ------------------------------------------------------------------ routing

    def router(self, session_id: str) -> CallRouter:
        router = self.routers.get(session_id)
        if router is None:
            router = CallRouter(session_id, self, provider="twilio")
            self.routers[session_id] = router
        return router

    def elapsed_ms(self, session_id):
        session = self.store.sessions.get(session_id)
        return max(0, int((time.monotonic() - session.created) * 1000)) if session else 0

    def trace(self, session_id, event, **fields):
        """Persist timing and control evidence without prompts, audio, or secrets."""
        session = self.store.find(session_id)
        if session is None:
            return
        log.info("operator_trace %s", json.dumps({"call_sid": session.canonical_call_sid,
            "session": session_id, "event": event, "elapsed_ms": self.elapsed_ms(session_id),
            "epoch": session.reply_epoch, "mode": session.mode, **fields}, separators=(",", ":")))
        if self.trace_callback is not None:
            try:
                self.trace_callback(session, event, self.elapsed_ms(session_id), fields)
            except Exception:
                log.warning("operator_trace_observer_unavailable")

    def output_diagnostic(self, session_id, role, details):
        fields = dict(details)
        event = fields.pop("event", "output")
        fields["role"] = role
        self.trace(session_id, "audio-" + event, **fields)

    def relay_ready(self, session_id):
        session = self.store.sessions.get(session_id)
        return bool(session and session.active and session.phase == CONNECTED)

    @property
    def voice_ready(self):
        return False

    async def _callback(self, callback, *args, _budget=3, **kwargs):
        if callback is None:
            return
        try:
            async with asyncio.timeout(_budget):
                await _maybe_await(callback(*args, **kwargs))
        except Exception as exc:
            log.warning("operator_observer_failed type=%s", type(exc).__name__)

    def on_audio(self, session_id: str, role: str, frame: bytes, timestamp_ms=None):
        session = self.store.sessions.get(session_id)
        if self.audio_sink is not None:
            self.audio_sink(session_id, role, frame)
        if self.audio_callback is not None and session is not None:
            try:
                self.audio_callback(session, role, frame,
                    self.elapsed_ms(session_id) if timestamp_ms is None else timestamp_ms)
            except Exception as exc:
                log.warning("operator_audio_observer_failed type=%s", type(exc).__name__)

    def output_audio(self, session_id, frame, kind):
        session = self.store.sessions.get(session_id)
        if self.output_callback is not None and session is not None:
            try:
                stamp = max(self.elapsed_ms(session_id), self._output_clocks.get(session_id, -20) + 20)
                self._output_clocks[session_id] = stamp
                self.output_callback(session, frame, stamp, kind)
            except Exception as exc:
                log.warning("operator_output_observer_failed type=%s", type(exc).__name__)

    async def transition_audio_mode(self, session_id, epoch, mode):
        await self.store.transition(session_id, epoch, mode)
        self.router(session_id).set_mode(mode)

    async def _notify_started(self, session):
        if session.canonical_call_sid and session.id not in self._started:
            self._started.add(session.id)
            await self._callback(self.call_start_callback, session)

    async def mark(self, session_id: str, role: str, name: str, state: str):
        recorded = state
        if state == "played" and self.store.mark_state(session_id, role, name) == "cleared":
            recorded = "played-after-clear"
        self.store.note_mark(session_id, role, name, recorded)
        waiter = self._mark_waiters.get((session_id, role, name))
        if waiter is not None and not waiter.done():
            if recorded == "played":
                waiter.set_result(True)
            elif recorded != "pending":
                waiter.set_exception(OperatorRejected("playback-interrupted"))

    async def wait_for_mark(self, session_id, name, *, timeout=6.0, role=REMOTE):
        future = asyncio.get_running_loop().create_future()
        key = (session_id, role, name)
        self._mark_waiters[key] = future
        try:
            if not await self.router(session_id).mark(role, name):
                raise OperatorRejected("remote-unavailable")
            return await asyncio.wait_for(future, timeout=timeout)
        finally:
            self._mark_waiters.pop(key, None)
            if not future.done():
                future.cancel()

    # ----------------------------------------------------------------- call flow

    async def start_outbound(self, to, goal, idempotency_key, *, browser_allowed=True,
                             browser_requested=False, provider=None):
        """Reserve the session, let the API answer, then dial in a tracked task."""
        session, reused = await self.store.reserve_outbound(
            to, goal, idempotency_key, voice_id=self.voice_id, browser_allowed=browser_allowed,
            browser_requested=browser_requested, provider=provider)
        if not reused and not session.browser_audio:
            self.store.spawn(self._dial_owner(session.id))
        return session, reused

    async def start_inbound(self, call_sid, caller, call_token="", *, provider="twilio"):
        session, reused = await self.store.reserve_inbound(call_sid, caller, call_token, provider=provider)
        if not reused:
            self.store.spawn(self._dial_owner(session.id))
        return session

    def inbound_twiml(self, session):
        leg = session.legs[REMOTE]
        return leg_twiml(
            self.settings.public_base_url, session.id, REMOTE,
            leg.generation, leg.token,
            prompt=getattr(self.settings, "greeting_name", "Phoney"),
            settings=self.settings,
            transcription_call_sid=session.canonical_call_sid,
        )

    async def _dial_owner(self, session_id: str):
        if not await self.store.begin_owner_dial(session_id):
            return
        session = self.store.sessions.get(session_id)
        if session is None:
            return
        leg = session.legs[OWNER]
        twiml = leg_twiml(
            self.settings.public_base_url, session_id, OWNER,
            leg.generation, leg.token,
            prompt=ACCEPT_PROMPT if session.direction == "outbound" else None,
            settings=self.settings,
        )
        await self._dial(session_id, OWNER, leg.destination, twiml)

    async def _dial_remote(self, session_id: str):
        session = self.store.sessions.get(session_id)
        if session is None:
            return
        leg = session.legs[REMOTE]
        twiml = leg_twiml(
            self.settings.public_base_url, session_id, REMOTE,
            leg.generation, leg.token,
            settings=self.settings,
        )
        await self._dial(session_id, REMOTE, leg.destination, twiml)

    async def _dial(self, session_id: str, role: str, destination: str, twiml: str):
        session = self.store.sessions.get(session_id)
        if session is None or not session.active:
            return
        call_sid = None
        try:
            forwarding = ({"caller_number": session.to, "call_token": session.call_token}
                          if session.direction == "inbound" and role == OWNER
                          and session.call_token else {})
            call_sid = await self.dialer.create_leg(
                to=destination, twiml=twiml,
                status_callback=self.settings.public_base_url
                + f"/twilio/status/{session_id}/{role}", **forwarding)
            await self.store.bind_call_sid(session_id, role, call_sid)
        except OperatorRejected as exc:
            log.warning("operator_dial_rejected session=%s role=%s reason=%s",
                        session_id, role, exc.reason)
            if (isinstance(call_sid, str) and CALL_SID.fullmatch(call_sid)
                    and session.legs[role].call_sid != call_sid):
                self.store.spawn(self._safe_end_call(role, call_sid))
            await self.end(session_id, f"{role}-dial-mismatch")
        except Exception as exc:
            log.warning("operator_dial_failed session=%s role=%s type=%s",
                        session_id, role, type(exc).__name__)
            await self.store.dial_failed(session_id, role)

    async def stream_started(self, session_id: str, role: str, stream_sid: str):
        self._cancel_disconnect_check(session_id, role)
        session = self.store.sessions.get(session_id)
        if session is None or not session.active:
            return
        if session.browser_audio and role == OWNER:
            await self.store.mark_owner_prompt(session_id)
            if await self.store.begin_remote_dial(session_id):
                self.router(session_id).start_cue(OWNER)
                self.store.spawn(self._dial_remote(session_id))
            return
        if session.direction == "inbound":
            if role == REMOTE:
                await self._notify_started(session)
                if not session.active:
                    return
            router = self.router(session_id)
            if all(router.attached(participant) for participant in ROLES):
                if await self.store.mark_connected(session_id):
                    router.stop_cue()
                    log.info("operator_connected session=%s", session_id)
            elif role == REMOTE and session.phase != CONNECTED:
                router.start_cue(REMOTE)
            return
        if role == OWNER:
            await self.store.mark_owner_prompt(session_id)
            return
        if not session.canonical_call_sid:
            session.canonical_call_sid = session.legs[REMOTE].call_sid
        await self._notify_started(session)
        if not session.active:
            return
        if await self.store.mark_connected(session_id):
            self.router(session_id).stop_cue()
            log.info("operator_connected session=%s", session_id)

    async def stream_stopped(self, session_id: str, role: str, reason: str):
        log.info("operator_stream_stopped session=%s role=%s reason=%s",
                 session_id, role, reason)
        session = self.store.sessions.get(session_id)
        if session is not None and session.browser_audio and role == OWNER:
            await self.end(session_id, "browser-disconnected")
            return
        if session is not None and session.mode != HUMAN:
            await self._release(session_id)
        if session is not None and session.active and hasattr(self.dialer, "read_status"):
            leg = session.legs[role]
            if not leg.attached and leg.call_sid:
                self._cancel_disconnect_check(session_id, role)
                self._disconnect_checks[(session_id, role)] = self.store.spawn(
                    self._recover_disconnected_leg(session_id, role, leg.generation, leg.call_sid))

    def _cancel_disconnect_check(self, session_id: str, role: str):
        task = self._disconnect_checks.pop((session_id, role), None)
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    def _still_disconnected(self, session_id, role, generation, call_sid):
        session = self.store.find(session_id)
        leg = session.legs.get(role) if session is not None else None
        return bool(session and session.active and leg and not leg.attached
                    and not leg.ended and leg.generation == generation and leg.call_sid == call_sid)

    async def _recover_disconnected_leg(self, session_id, role, generation, call_sid):
        key = (session_id, role)
        try:
            for delay in DISCONNECT_STATUS_DELAYS:
                await asyncio.sleep(delay)
                if not self._still_disconnected(session_id, role, generation, call_sid):
                    return
                try:
                    status = await asyncio.wait_for(self.dialer.read_status(call_sid),
                                                    timeout=STATUS_FETCH_SECONDS)
                except Exception as exc:
                    log.warning("operator_disconnect_status_failed session=%s role=%s type=%s",
                                session_id, role, type(exc).__name__)
                    continue
                if not self._still_disconnected(session_id, role, generation, call_sid):
                    return
                if status.get("status") not in TERMINAL_STATUSES:
                    continue
                result = await self.store.record_status(session_id, role, call_sid,
                    status["status"], duration=status.get("duration_seconds"))
                if result["action"] == "terminal":
                    log.info("operator_missed_status_recovered session=%s role=%s status=%s",
                             session_id, role, status["status"])
                    await self.end(session_id, f"{role}-{result['reason']}")
                return
        finally:
            if self._disconnect_checks.get(key) is asyncio.current_task():
                self._disconnect_checks.pop(key, None)

    async def dtmf(self, session_id: str, digit: str):
        session = self.store.sessions.get(session_id)
        if session is None or not session.active:
            return
        if session.phase == OWNER_PROMPT:
            if digit != ACCEPT_DIGIT:
                return
            if session.direction == "inbound":
                if not self.router(session_id).attached(REMOTE):
                    return
                await self.store.mark_connected(session_id)
                self.router(session_id).stop_cue()
                return
            if not await self.store.begin_remote_dial(session_id):
                return
            self.router(session_id).start_cue(OWNER)
            self.store.spawn(self._dial_remote(session_id))
            return
        if session.phase != CONNECTED:
            log.info("operator_dtmf_early digit=%s phase=%s", digit, session.phase)
            return
        command = self._keypad(session_id).feed(digit, mode=session.mode)
        await self._run_command(session_id, command)
        self._arm_keypad(session_id)

    # ------------------------------------------------------------------- keypad

    def _keypad(self, session_id: str) -> Keypad:
        keypad = self.keypads.get(session_id)
        if keypad is None:
            keypad = self.keypad_factory()
            self.keypads[session_id] = keypad
        return keypad

    def _arm_keypad(self, session_id: str):
        session = self.store.sessions.get(session_id)
        keypad = self.keypads.get(session_id)
        task = self.keys.pop(session_id, None)
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
        if session is None or not session.active or keypad is None:
            return
        remaining = keypad.remaining()
        if remaining is None:
            return
        self.keys[session_id] = asyncio.create_task(self._keypad_due(session_id, remaining))

    async def _keypad_due(self, session_id: str, delay: float):
        try:
            await asyncio.sleep(delay)
            keypad = self.keypads.get(session_id)
            command = keypad.expire() if keypad is not None else None
            if command is not None:
                await self._run_command(session_id, command)
                self._arm_keypad(session_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.error("operator_keypad_timer_failed type=%s", type(exc).__name__)
        finally:
            if self.keys.get(session_id) is asyncio.current_task():
                self.keys.pop(session_id, None)

    async def _run_command(self, session_id: str, command: Command):
        if command.kind == PROFILE:
            self.trace(session_id, "shortcut", slot=command.value)
            log.info("operator_takeover_refused session=%s reason=voice-not-ready", session_id)
        elif command.kind == RELEASE:
            self.trace(session_id, "release-shortcut")
            await self._release(session_id)
        elif command.kind in (DIGITS, HASH):
            await self._queue_ivr(session_id, command.value)
        elif command.reason in REPORTED:
            log.info("operator_keypad_ignored session=%s reason=%s",
                     session_id, command.reason)

    async def _take_over(self, session_id: str, key: str, *, request_id=None):
        try:
            return await self.takeover(session_id, key, request_id=request_id)
        except OperatorRejected as exc:
            log.info("operator_takeover_refused session=%s reason=%s", session_id, exc.reason)
            return False

    async def takeover(self, session_id, slot, *, request_id=None):
        session = self.store.find(session_id)
        if session is None or not session.active:
            raise OperatorRejected("unknown-session")
        raise OperatorRejected("voice-not-ready")

    async def _release(self, session_id: str):
        self.trace(session_id, "return-to-human")
        try:
            await self.store.set_mode(session_id, HUMAN)
        except OperatorRejected as exc:
            log.warning("operator_release_rejected session=%s reason=%s", session_id, exc.reason)
            return
        result = self.router(session_id).set_mode(HUMAN)
        if result is None:
            result = self.router(session_id).clear(REMOTE)
        self._note_cleared(session_id, result)
        self._note_interrupted(session_id)
        log.info("operator_release session=%s", session_id)

    async def _queue_ivr(self, session_id: str, digits: str):
        if self.digit_sender is None:
            log.info("operator_ivr_digits_unmapped session=%s count=%d",
                     session_id, len(digits))
            return
        await self.digit_sender(session_id, digits)

    def _note_cleared(self, session_id: str, result):
        for role, name in (result or {}).get("marks", ()):
            self.store.note_mark(session_id, role, name, "cleared")

    def _note_interrupted(self, session_id: str):
        session = self.store.sessions.get(session_id)
        leg = session.legs.get(REMOTE) if session is not None else None
        if leg is None:
            return
        for name, state in list(leg.marks.items()):
            if state == "pending":
                self.store.note_mark(session_id, REMOTE, name, "cleared")

    def _stop_session_tasks(self, session_id: str):
        for role in ROLES:
            self._cancel_disconnect_check(session_id, role)
        task = self.keys.pop(session_id, None)
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
        self.keypads.pop(session_id, None)
        self._takeover_requests.pop(session_id, None)
        self._output_clocks.pop(session_id, None)

    async def _on_session_end(self, session_id: str):
        self._stop_session_tasks(session_id)
        router = self.routers.pop(session_id, None)
        if router is not None:
            router.close()
        session = self.store.find(session_id)
        if session is not None:
            await self._callback(self.call_end_callback, session, _budget=35)

    async def set_mode(self, session_id: str, mode: str, *, slot=None):
        if mode == AGENT:
            return await self.takeover(session_id, slot)
        if mode != HUMAN:
            raise OperatorRejected("invalid-mode")
        session = self.store.find(session_id)
        if session is None:
            raise OperatorRejected("unknown-session")
        if not session.active:
            raise OperatorRejected("session-ended")
        changed = session.mode != HUMAN
        await self._release(session_id)
        return changed

    async def on_timeout(self, session: OperatorSession, reason: str):
        await self.end(session.id, reason)

    async def end(self, session_id: str, reason: str = "admin-end"):
        session = self.store.find(session_id)
        if session is None:
            raise OperatorRejected("unknown-session")
        router = self.routers.pop(session_id, None)
        if router is not None:
            router.close()
        for role, call_sid in await self.store.end(session_id, reason, notify=False):
            self.store.spawn(self._safe_end_call(role, call_sid))
        await self.store._notify_end(session_id)
        return session

    async def _safe_end_call(self, role: str, call_sid: str):
        try:
            await self.dialer.end_call(call_sid)
        except Exception as exc:
            log.warning("operator_end_call_failed role=%s type=%s", role, type(exc).__name__)


class OperatorController(NativeConferenceMixin, RelayOperatorController):
    """Select native conference routing per session, with the relay as fallback."""


def _status_for(reason: str) -> int:
    if reason == "provider-unavailable":
        return 409
    if reason == "capacity":
        return 429
    if reason == "destination-not-allowed":
        return 403
    if reason in {"draining", "shutting-down", "not-configured"}:
        return 503
    return 400


def _xml(response) -> Response:
    return Response(str(response), media_type="application/xml")


def register_operator_routes(app: FastAPI, settings, store: OperatorSessions,
                             dialer=None, *, registry=None,
                             on_call_start=None, on_call_end=None,
                             on_audio=None, on_native_audio=None,
                             on_output_audio=None, require_owner=None,
                             voicemail_store=None, transcription_manager=None,
                             on_trace=None) -> OperatorController:
    """Mount the Twilio operator bridge beside the conference path."""
    controller = OperatorController(
        settings, store, dialer, registry=registry,
        on_call_start=on_call_start, on_call_end=on_call_end,
        on_audio=on_audio, on_native_audio=on_native_audio,
        on_output_audio=on_output_audio,
        voicemail_store=voicemail_store, on_trace=on_trace,
    )
    app.state.operator = store
    app.state.operator_controller = controller
    validate_twilio = twilio_validator(settings)
    register_native_routes(app, settings, store, controller, validate_twilio)

    def admin_authenticated(request: Request):
        token = str(getattr(settings, "operator_admin_token", ""))
        return bool(token and hmac.compare_digest(
                request.headers.get("authorization", "").encode(), ("Bearer " + token).encode()))

    async def require_admin(request: Request):
        if not admin_authenticated(request):
            if require_owner is None or not getattr(settings, "agent_management_enabled", False):
                raise HTTPException(403, "Owner authentication required")
            authorized = (await require_owner(request) if inspect.iscoroutinefunction(require_owner)
                          else await asyncio.to_thread(require_owner, request))
            if authorized is False:
                raise HTTPException(403, "Owner authentication required")

    def owner_management_enabled():
        return bool(getattr(settings, "agent_management_enabled", False)
                    and registry is not None and registry.enabled)

    async def owner_access(request: Request):
        return (owner_management_enabled()
                and await asyncio.to_thread(owner_authenticated, request, registry))

    async def require_call_access(request: Request):
        if not getattr(settings, "public_calling_enabled", False):
            await require_admin(request)
            return True
        if admin_authenticated(request):
            return True
        if request.method not in {"GET", "HEAD"}:
            require_agent_origin(request, settings)
        return bool(await owner_access(request))

    def visible_session(session_id, full_access):
        session = store.find(session_id)
        if session is None:
            raise HTTPException(404, "Unknown session")
        if not full_access and (session.direction != "outbound" or session.browser_audio):
            raise HTTPException(403, "Owner authentication required")
        return session

    def call_status_view(session, full_access):
        status = session.to_status()
        if full_access:
            return status
        return {key: status[key] for key in ("id", "direction", "to", "phase", "ended_reason")}

    @app.get("/api/calls/config")
    async def call_config(request: Request):
        authenticated = bool(admin_authenticated(request) or await owner_access(request))
        public_calling = bool(getattr(settings, "public_calling_enabled", False))
        result = {
            "authenticated": bool(authenticated),
            "default_provider": "twilio",
            "providers": [{"id": "twilio", "label": "Twilio"}],
            "public_calling": public_calling,
            "enabled": bool((authenticated or owner_management_enabled() or public_calling)
                            and store.ready and (store.allowed or store.allowed_countries)
                            and not store.draining and not store.closed),
            "owner_label": None, "destinations": [], "countries": [],
            "active_session": None, "busy": False,
        }
        if authenticated or public_calling:
            active = next((session for session in store.sessions.values()
                           if session.active and session.direction == "outbound"
                           and (authenticated or not session.browser_audio)), None)
            result.update(
                owner_label=("•••• " + settings.owner_number[-4:]
                             if settings.owner_number else None),
                destinations=list(settings.allowed_destinations),
                countries=sorted(store.allowed_countries),
                active_session=call_status_view(active, authenticated) if active is not None else None,
                busy=store.active_count > 0,
            )
        if authenticated:
            result["self_call_number"] = (settings.owner_number
                if settings.owner_number != settings.twilio_number else "")
            result["browser_voice_enabled"] = bool(getattr(settings, "browser_voice_enabled", False))
            result["manual_takeover_enabled"] = False
            result["voice_ready"] = False
            result["agents"] = []
        return JSONResponse(result, headers=SAFE_HEADERS)

    @app.get("/api/operator/sessions", dependencies=[Depends(require_admin)])
    async def active_sessions():
        return JSONResponse(
            {"sessions": [session.to_status() for session in store.sessions.values()
                          if session.active and session.phase == CONNECTED],
             "voice_ready": False},
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/sessions/{session_id}/takeover", dependencies=[Depends(require_admin)])
    async def session_takeover(session_id: str, request: Request):
        try:
            payload = await request.json()
        except ValueError:
            raise HTTPException(400, "Expected a JSON object") from None
        if not isinstance(payload, dict) or set(payload) != {"slot"}:
            raise HTTPException(400, 'Expected {"slot": "1"} through {"slot": "9"}')
        try:
            changed = await controller.takeover(session_id, payload["slot"])
        except OperatorRejected as exc:
            raise HTTPException(404 if exc.reason == "unknown-session" else 409,
                                f"Cannot take over: {exc.reason}") from None
        session = store.find(session_id)
        return JSONResponse({"session_id": session_id, "mode": session.mode,
                             "slot": payload["slot"], "changed": changed},
                            headers={"Cache-Control": "no-store"})

    @app.post("/api/calls/outbound", status_code=202)
    async def outbound(request: Request, full_access=Depends(require_call_access)):
        if not store.ready:
            raise HTTPException(503, "The operator bridge is not configured")
        try:
            payload = await request.json()
        except ValueError:
            raise HTTPException(400, "Expected a JSON object") from None
        if (not isinstance(payload, dict) or "to" not in payload
                or set(payload) - {"to", "goal", "browser_audio", "provider"} or not isinstance(payload["to"], str)
                or not isinstance(payload.get("goal", ""), str)
                or not isinstance(payload.get("provider", "twilio"), str)
                or payload.get("provider", "twilio") != "twilio"
                or type(payload.get("browser_audio", False)) is not bool):
            raise HTTPException(400, 'Expected {"to": "<permitted E.164>", "goal": "..."}')
        if not full_access and payload["to"].strip() == settings.owner_number:
            raise HTTPException(403, "Owner authentication required for browser calling")
        if payload.get("browser_audio", False):
            if not full_access:
                raise HTTPException(403, "Owner authentication required for browser calling")
            if not getattr(settings, "browser_voice_enabled", False):
                raise HTTPException(409, "Browser Voice SDK calling is disabled")
        try:
            session, reused = await controller.start_outbound(
                payload["to"], payload.get("goal", ""), request.headers.get("idempotency-key", ""),
                browser_allowed=bool(full_access), browser_requested=payload.get("browser_audio", False),
                provider="twilio")
        except OperatorRejected as exc:
            raise HTTPException(_status_for(exc.reason),
                                f"Cannot start a call: {exc.reason}") from None
        return JSONResponse({"session_id": session.id, "phase": session.phase,
                             "provider": session.provider,
                             "browser_audio": session.browser_audio,
                             "audio_path": "native-conference" if session.native_conference else "relay",
                             "duplicate": reused,
                             "status_url": f"/api/sessions/{session.id}"},
                            status_code=202, headers={"Cache-Control": "no-store"})

    @app.post("/api/sessions/{session_id}/browser-token", dependencies=[Depends(require_admin)])
    async def browser_token(session_id: str):
        try:
            session = store.find(session_id)
            if session and session.native_conference:
                nonce = await store.issue_browser_voice_nonce(session_id)
                token = browser_voice_token(settings, session)
                grant = {"transport": "twilio-voice-sdk", "token": token,
                         "params": {"SessionId": session_id, "Token": nonce}}
            else:
                token = await store.issue_browser_token(session_id)
                grant = {"url": f"/browser-media/{session_id}/", "token": token,
                         "audio_format": "ulaw", "sample_rate": 8000, "frame_bytes": 160}
        except OperatorRejected as exc:
            raise HTTPException(404 if exc.reason == "unknown-session" else 409,
                                f"Cannot attach browser audio: {exc.reason}") from None
        return JSONResponse(grant,
                            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    @app.websocket("/browser-media/{session_id}/")
    async def browser_socket(websocket: WebSocket, session_id: str):
        session = store.find(session_id)
        origins = websocket.headers.getlist("origin")
        try:
            origin = urlsplit(origins[0]) if len(origins) == 1 else None
            allowed = urlsplit(settings.public_base_url)
            same_origin = bool(origin and origin.scheme == allowed.scheme
                and origin.hostname == allowed.hostname
                and (origin.port or 443) == (allowed.port or 443)
                and not origin.username and not origin.password
                and origin.path in {"", "/"} and not origin.query and not origin.fragment)
        except ValueError:
            same_origin = False
        if (session is None or not session.active or not session.browser_audio or session.native_conference
                or not same_origin or websocket.scope.get("query_string")):
            await websocket.close(code=1008)
            return
        await controller.router(session_id).serve_browser(websocket, store)

    @app.websocket("/media/{session_id}/{role}/")
    async def bridge_socket(websocket: WebSocket, session_id: str, role: str):
        session = store.find(session_id)
        if (role not in ROLES or session is None or session.provider != "twilio"
                or not session.active or session.native_conference
                or session.legs[role].transport != "phone"
                or not valid_media_signature(settings, websocket)):
            log.warning("operator_handshake_rejected session=%s role=%s", session_id, role)
            await websocket.close(code=1008)
            return
        await controller.router(session_id).serve(websocket, role, store)

    @app.post("/twilio/status/{session_id}/{role}")
    async def leg_status(session_id: str, role: str, form=Depends(validate_twilio)):
        if role not in ROLES:
            raise HTTPException(400, "Unknown operator role")
        call_sid = require_sid(form.get("CallSid"))
        raw_duration = str(form.get("CallDuration", ""))
        duration = (int(raw_duration) if raw_duration.isascii() and raw_duration.isdecimal()
                    and len(raw_duration) <= 6 else None)
        try:
            result = await store.record_status(session_id, role, call_sid,
                                               form.get("CallStatus"), duration=duration)
        except OperatorRejected as exc:
            raise HTTPException(400, f"Call callback does not match: {exc.reason}") from None
        if (controller.is_native(session_id) and role == OWNER
                and result["action"] == "accepted" and form.get("CallStatus") == "in-progress"):
            await store.mark_owner_prompt(session_id)
        if result["action"] == "terminal":
            await controller.end(session_id, f"{role}-{result['reason']}")
            log.info("operator_call_ended session=%s role=%s reason=%s",
                     session_id, role, result["reason"])
        return Response(status_code=204)

    @app.post("/twilio/reconnect/{session_id}/{role}")
    async def leg_reconnect(session_id: str, role: str, form=Depends(validate_twilio)):
        if role not in ROLES:
            raise HTTPException(400, "Unknown operator role")
        call_sid = require_sid(form.get("CallSid"))
        session = store.find(session_id)
        if session is None or not session.active:
            response = VoiceResponse()
            response.hangup()
            return _xml(response)
        leg = session.legs[role]
        if leg.transport != "phone":
            raise HTTPException(400, "Recovery callback does not match the transport")
        if leg.call_sid and leg.call_sid != call_sid:
            raise HTTPException(400, "Recovery callback does not match the leg")
        if session.voicemail_fallback and role == REMOTE:
            if session.voicemail_phase == "complete":
                return _xml(voicemail_closing_twiml(settings))
            return _xml(voicemail_recording_twiml(settings, call_sid))
        try:
            leg = await store.rotate_token(session_id, role)
        except OperatorRejected as exc:
            log.warning("operator_reconnect_rejected session=%s role=%s reason=%s",
                        session_id, role, exc.reason)
            await controller.end(session_id, f"{role}-{exc.reason}")
            response = VoiceResponse()
            response.hangup()
            return _xml(response)
        return _xml(leg_twiml(settings.public_base_url, session_id, role,
                              leg.generation, leg.token, settings=settings))

    async def fallback_receipt(call_sid, form):
        require_sid(call_sid)
        if require_sid(form.get("CallSid")) != call_sid or voicemail_store is None:
            raise HTTPException(400, "Voicemail callback does not match the call")
        await voicemail_store.restore(call_sid)
        receipt = await asyncio.to_thread(voicemail_store.get, call_sid)
        if receipt is None or receipt["mode"] != "voicemail_fallback":
            raise HTTPException(400, "Unknown voicemail recording")
        return receipt

    async def retire_fallback(call_sid, reason):
        session = next((s for s in store.sessions.values()
                        if s.canonical_call_sid == call_sid and s.voicemail_fallback and s.active), None)
        if session is not None:
            await controller.end(session.id, reason)

    @app.post("/twilio/voicemail/finished/{call_sid}")
    async def fallback_finished(call_sid: str, form=Depends(validate_twilio)):
        await fallback_receipt(call_sid, form)
        voicemail_store.finish(call_sid)
        await retire_fallback(call_sid, "voicemail-recording-finished")
        response = VoiceResponse()
        response.hangup()
        return _xml(response)

    @app.post("/twilio/voicemail/recording/{call_sid}")
    async def fallback_recording(call_sid: str, form=Depends(validate_twilio)):
        await fallback_receipt(call_sid, form)
        recording_sid = require_sid(form.get("RecordingSid"), "RE")
        if form.get("RecordingSource", "RecordVerb") != "RecordVerb":
            raise HTTPException(400, "Unexpected recording source")
        raw = str(form.get("RecordingDuration", ""))
        if raw and (not raw.isascii() or not raw.isdecimal() or len(raw) > 4):
            raise HTTPException(400, "Invalid recording duration")
        status = str(form.get("RecordingStatus", ""))
        if not voicemail_store.recording(call_sid, recording_sid, status, int(raw) if raw else None):
            raise HTTPException(400, "Unknown or mismatched voicemail recording")
        if status in {"completed", "absent", "failed"}:
            await retire_fallback(call_sid, f"voicemail-recording-{status}")
        return Response(status_code=204)

    @app.post("/twilio/voicemail/transcription/{call_sid}")
    async def fallback_transcription(call_sid: str, form=Depends(validate_twilio)):
        await fallback_receipt(call_sid, form)
        transcription_sid = require_sid(form.get("TranscriptionSid"), "TR")
        status = str(form.get("TranscriptionStatus", "")).strip().lower()
        if status not in {"completed", "failed"}:
            raise HTTPException(400, "Unexpected voicemail transcription status")
        if transcription_manager is not None:
            try:
                transcription_manager.record_voicemail_transcript(
                    call_sid,
                    text=str(form.get("TranscriptionText", "")),
                    status=status,
                    transcription_sid=transcription_sid,
                    recording_sid=str(form.get("RecordingSid", "")),
                )
            except ValueError:
                raise HTTPException(400, "Invalid voicemail transcription callback") from None
        return Response(status_code=204)

    @app.get("/api/voicemails/{call_sid}/audio")
    async def fallback_audio(call_sid: str):
        require_sid(call_sid)
        receipt = (await asyncio.to_thread(voicemail_store.get, call_sid)
                   if voicemail_store is not None else None)
        if (receipt is None or receipt["mode"] not in {"voicemail_fallback", "voicemail_stub"}
                or receipt["recording_status"] != "completed" or not receipt["recording_sid"]):
            raise HTTPException(404, "Voicemail audio is not available")
        try:
            async with asyncio.timeout(20):
                audio = await controller.dialer.recording_audio(receipt["recording_sid"])
        except Exception:
            raise HTTPException(502, "Voicemail audio is temporarily unavailable") from None
        return Response(audio, media_type="audio/wav", headers={"Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
            "Content-Disposition": f'inline; filename="{call_sid}-voicemail.wav"'})

    @app.get("/api/sessions/{session_id}")
    async def session_status(session_id: str, full_access: bool = Depends(require_call_access)):
        session = visible_session(session_id, full_access)
        return JSONResponse(call_status_view(session, full_access), headers=SAFE_HEADERS)

    @app.post("/api/sessions/{session_id}/mode", dependencies=[Depends(require_admin)])
    async def session_mode(session_id: str, request: Request):
        try:
            payload = await request.json()
        except ValueError:
            raise HTTPException(400, "Expected a JSON object") from None
        if (not isinstance(payload, dict) or set(payload) not in ({"mode"}, {"mode", "slot"})
                or payload["mode"] not in (HUMAN, AGENT)
                or (payload["mode"] == AGENT and "slot" not in payload)
                or (payload["mode"] == HUMAN and "slot" in payload)):
            raise HTTPException(400, 'Use {"mode": "human"}, or {"mode": "agent", "slot": "1"}')
        try:
            changed = await controller.set_mode(session_id, payload["mode"], slot=payload.get("slot"))
        except OperatorRejected as exc:
            raise HTTPException(404 if exc.reason == "unknown-session" else 409,
                                f"Cannot change mode: {exc.reason}") from None
        return JSONResponse({"session_id": session_id, "mode": store.find(session_id).mode,
                             "changed": changed}, headers={"Cache-Control": "no-store"})

    @app.post("/api/sessions/{session_id}/end")
    async def session_end(session_id: str, full_access: bool = Depends(require_call_access)):
        visible_session(session_id, full_access)
        try:
            session = await controller.end(session_id, "admin-end")
        except OperatorRejected:
            raise HTTPException(404, "Unknown session") from None
        return JSONResponse(call_status_view(session, full_access), headers=SAFE_HEADERS)

    return controller
