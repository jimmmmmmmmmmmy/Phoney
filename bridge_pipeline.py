"""Adapt authenticated Twilio operator legs to the dashboard data pipeline.

One real remote CallSid and first remote StreamSid identify a call. The router
supplies session-relative timestamps across both legs/reconnects.
"""

import asyncio
import logging

log = logging.getLogger("uvicorn.error")


class BridgePipeline:
    def __init__(self, settings, capture, transcription, details, voicemails=None, recordings=None,
                 quality=None):
        self.settings = settings
        self.capture = capture
        self.transcription = transcription
        self.details = details
        self.voicemails, self.recordings = voicemails, recordings
        self.quality = quality
        self.controller = None
        self.calls = {}
        self.started = set()
        self.capture_failed = set()
        self.closed = False
        self.ending = set()

    @property
    def active_call_ids(self):
        return set(self.calls)

    @property
    def pending_count(self):
        return len(self.ending) + (self.quality.pending_count if self.quality else 0)

    async def start(self, session):
        sid = session.canonical_call_sid
        if not sid or sid in self.calls or self.closed:
            return
        self.calls[sid] = session
        if self.quality is not None:
            self.quality.start(sid)
        await asyncio.to_thread(self.details.start, sid, session.to, session.created_at)

    def _ensure(self, session):
        sid = session.canonical_call_sid
        if not sid or sid not in self.calls or self.closed:
            return False
        if sid not in self.started:
            remote = session.legs.get("remote")
            stream_sid = remote.stream_sid if remote else ""
            if not stream_sid:
                return False
            self.transcription.start(sid, stream_sid)
            transcript = self.transcription.sessions.get(sid)
            if transcript is not None:
                transcript.started_at = session.created_at
            try:
                self.capture.start_external(sid, stream_sid, started_at=session.created_at)
            except (ValueError, RuntimeError, OSError):
                self.capture_failed.add(sid)
                log.warning("bridge_capture_unavailable")
            self.started.add(sid)
        for role, leg in session.legs.items():
            self.capture.note_source(sid, role=role, stream_sid=leg.stream_sid,
                                     generation=leg.generation)
        return True

    def audio(self, session, role, frame, timestamp_ms):
        if role != "remote" or not self._ensure(session):
            return
        sid = session.canonical_call_sid
        if sid not in self.capture_failed:
            self.capture.offer_external(sid, "inbound", timestamp_ms, frame)
        self.transcription.offer(sid, "inbound", timestamp_ms, frame)

    def native_audio(self, session, role, track, frame, timestamp_ms):
        """Observe native conference legs without relaying either microphone."""
        if role == "remote" and track == "inbound":
            self.audio(session, role, frame, timestamp_ms)
            return
        if (role, track) not in {("remote", "outbound"), ("owner", "inbound")}:
            return
        if not self._ensure(session):
            return
        sid = session.canonical_call_sid
        if role == "remote":
            if sid not in self.capture_failed:
                self.capture.offer_external(sid, "outbound", timestamp_ms, frame)
        else:
            suppressed = (getattr(session, "native_owner_muted", False)
                          or getattr(session, "phase", "") != "connected")
            self.transcription.offer(sid, "outbound", timestamp_ms,
                                     b"\xff" * len(frame) if suppressed else frame)

    def output(self, session, frame, timestamp_ms, kind):
        if self.quality is not None and kind in {"agent", "announcement", "silence"}:
            self.quality.audio(session.canonical_call_sid, "sent", frame, timestamp_ms, kind=kind)
        if getattr(session, "native_conference", False):
            return
        if not self._ensure(session):
            return
        sid = session.canonical_call_sid
        if sid not in self.capture_failed:
            self.capture.offer_external(sid, "outbound", timestamp_ms, frame)
        self.transcription.offer(sid, "outbound", timestamp_ms,
                                 frame if kind == "human" else b"\xff" * len(frame))

    async def end(self, session):
        sid = session.canonical_call_sid
        if not sid or sid not in self.calls or sid in self.ending:
            return
        self.ending.add(sid)
        try:
            self.transcription.finish(sid, "call-ended")
            try:
                await self.capture.finish(sid)
            finally:
                await asyncio.to_thread(self.details.finish, sid,
                                        duration_seconds=getattr(session, "duration_seconds", None))
        finally:
            if self.quality is not None:
                await self.quality.finish(sid)
            self.calls.pop(sid, None)
            self.started.discard(sid)
            self.capture_failed.discard(sid)
            self.ending.discard(sid)

    async def close(self):
        for session in list(self.calls.values()):
            await self.end(session)
        self.closed = True
