"""Twilio-native live and voicemail transcription storage and webhook handling.

Handles signed Twilio Real-Time Transcription callbacks (<Start><Transcription>)
and Twilio <Record transcribe="true"> voicemail transcription callbacks without
requiring any third-party speech-to-text API key.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Mapping
import copy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
import re
import time

from . import storage

TRACKS = ("inbound", "outbound")
MEANINGS = {"inbound": "caller-input", "outbound": "caller-playback"}
TRACK_MAP = {
    "inbound": "inbound",
    "inbound_track": "inbound",
    "outbound": "outbound",
    "outbound_track": "outbound",
    "both_tracks": "inbound",
}
MAX_ACTIVE = 16
MAX_SEGMENTS = 2000
MAX_TEXT = 2000
MAX_SESSION_TEXT = 100_000
STORE_SECONDS = 5.0
SID = re.compile(r"CA[0-9a-fA-F]{32}\Z")
STREAM_OR_TRANSCRIPTION_SID = re.compile(r"(?:MZ|GT|TR)[0-9a-fA-F]{32}\Z")
ERRORS = {
    "provider-unavailable", "provider-error", "provider-disconnected", "result-invalid",
    "audio-queue-overflow", "audio-order", "invalid-audio", "duration-limit",
    "transcript-limit", "flush-timeout", "send-timeout", "server-shutdown", "capacity-limit",
}
FINISH_REASONS = {
    "call-ended", "stream-stopped", "transcription-stopped", "voicemail-transcribed",
    "socket-disconnected", "duration-limit", "server-shutdown", "storage-error",
    "storage-timeout", "low-disk-space", "queue-overflow", "invalid-message",
    "stream-error", "capture-ended",
}


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_timestamp_ms(value: str | None, started_at: str, fallback_ms: int) -> int:
    if not isinstance(value, str) or not value.strip():
        return max(0, fallback_ms)
    try:
        stamp = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        origin = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
        delta = round((stamp - origin).total_seconds() * 1000)
        return max(0, min(delta, 3_600_000))
    except (ValueError, TypeError, OverflowError):
        return max(0, fallback_ms)


@dataclass
class _Track:
    name: str
    status: str = "live"
    error: str = ""
    interim: str = ""
    finishing: bool = False
    last_end_ms: int = 0


@dataclass
class _Session:
    call_sid: str
    stream_sid: str = ""
    provider: str = "twilio"
    model: str = "google"
    started_at: str = field(default_factory=now)
    started_mono: float = field(default_factory=time.monotonic)
    ended_at: str | None = None
    status: str = "live"
    finish_reason: str = ""
    storage_error: str = ""
    tracks: dict = field(default_factory=lambda: {name: _Track(name) for name in TRACKS})
    segments: list = field(default_factory=list)
    seen_sequences: set = field(default_factory=set)
    text_chars: int = 0
    finishing: bool = False


class TranscriptionManager:
    def __init__(self, settings, connector=None, on_segment=None, on_failure=None):
        self.settings = settings
        self.enabled = bool(getattr(settings, "transcription_enabled", False))
        self.model = getattr(settings, "twilio_transcription_engine", "google")
        self.on_segment = on_segment
        self.on_failure = on_failure
        self.sessions: dict[str, _Session] = {}
        self.storage_tasks: set[asyncio.Task] = set()
        self._last_write: dict[str, asyncio.Task] = {}
        self.history: list[dict] = []
        self.seen: deque[str] = deque(maxlen=1000)
        self.revision = 0
        self.closed = False
        self.storage_error = ""
        self.archive = storage.ArchiveIndex(
            getattr(settings, "transcript_storage_dir", ""),
            self._valid_history,
        )
        if self.enabled:
            try:
                self.history = [
                    item for item in storage.load(settings.transcript_storage_dir)
                    if self._valid_history(item)
                ]
                self.seen.extend(item["call_sid"] for item in self.history)
                if self.history:
                    self.revision += 1
            except (OSError, ValueError, TypeError):
                self.storage_error = "storage-unavailable"

    @property
    def active_count(self) -> int:
        return len(self.sessions) + sum(not task.done() for task in self.storage_tasks)

    def _touch(self):
        self.revision += 1

    def archive_snapshot(self):
        return self.archive.snapshot()

    def get_saved_call(self, call_sid):
        """Disk-only lookup; dashboard keeps active/in-memory calls authoritative."""
        try:
            document = storage.load_call(self.settings.transcript_storage_dir, call_sid)
            return document if document and self._valid_history(document) else None
        except (OSError, ValueError, TypeError):
            return None

    def _notify_segment(self, call_sid, segment, final):
        if self.on_segment is not None:
            try:
                event = dict(segment)
                event["speech_final"] = bool(final)
                self.on_segment(call_sid, event, final)
            except Exception:
                pass

    def call_segments(self, call_sid):
        session = self.sessions.get(call_sid)
        if session is not None:
            segments = session.segments
        else:
            document = next((item for item in self.history if item["call_sid"] == call_sid), None)
            segments = document["segments"] if document else []
        return copy.deepcopy(sorted(segments, key=lambda item: (item["start_ms"], item["id"])))

    def add_agent_segment(self, call_sid, text, start_ms, end_ms, *, name="Agent", delivery="played"):
        """Record delivered agent text into an active transcript session."""
        session = self.sessions.get(call_sid)
        if (session is None or session.finishing or not isinstance(text, str)
                or not text.strip() or len(text) > MAX_TEXT
                or type(start_ms) is not int or type(end_ms) is not int
                or not 0 <= start_ms <= end_ms <= self.settings.media_max_seconds * 1000
                or delivery not in {"played", "interrupted"}
                or not isinstance(name, str) or not 1 <= len(name.strip()) <= 80
                or any(ord(c) < 32 for c in name)):
            return False
        if (len(session.segments) >= MAX_SEGMENTS
                or session.text_chars + len(text) > MAX_SESSION_TEXT):
            return False
        segment = {
            "id": f"agent-{len(session.segments)}",
            "track": "outbound",
            "start_ms": start_ms,
            "end_ms": end_ms,
            "text": text.strip(),
            "confidence": 1.0,
            "source": "agent",
            "speaker": name.strip(),
            "delivery": delivery,
        }
        session.segments.append(segment)
        session.text_chars += len(segment["text"])
        self._touch()
        return True

    def start(self, call_sid: str, stream_sid: str = "") -> None:
        if (not self.enabled or self.closed or call_sid in self.sessions
                or not isinstance(call_sid, str) or not SID.fullmatch(call_sid)):
            return
        if stream_sid and (not isinstance(stream_sid, str)
                           or not STREAM_OR_TRANSCRIPTION_SID.fullmatch(stream_sid)):
            return
        if len(self.sessions) >= MAX_ACTIVE:
            rejected = _Session(call_sid, stream_sid, model=self.model)
            rejected.status = "failed"
            rejected.ended_at = now()
            rejected.finish_reason = "capacity-limit"
            rejected.storage_error = "not-recorded"
            for track in rejected.tracks.values():
                track.status = "failed"
                track.error = "capacity-limit"
            self._upsert_history(self._document(rejected))
            self.seen.append(call_sid)
            self._touch()
            return
        session = _Session(call_sid, stream_sid, model=self.model)
        self.sessions[call_sid] = session
        self.seen.append(call_sid)
        self._touch()

    def offer(self, call_sid: str, track: str, timestamp_ms: int, payload: bytes) -> None:
        """CaptureManager observer hook; Twilio transcribes audio on Twilio's side."""
        return

    def handle_twilio_event(self, call_sid: str, form: Mapping) -> bool:
        """Process one signed Twilio Real-Time Transcription status callback."""
        if not self.enabled or self.closed or not SID.fullmatch(call_sid):
            return False
        event = str(form.get("TranscriptionEvent", "")).strip()
        if event not in {
            "transcription-started", "transcription-content",
            "transcription-stopped", "transcription-error",
        }:
            raise ValueError("Unknown transcription event")
        transcription_sid = str(form.get("TranscriptionSid", "")).strip()
        if transcription_sid and not STREAM_OR_TRANSCRIPTION_SID.fullmatch(transcription_sid):
            raise ValueError("Invalid transcription SID")

        session = self.sessions.get(call_sid)
        if session is None:
            if event == "transcription-stopped":
                return True
            self.start(call_sid, transcription_sid)
            session = self.sessions.get(call_sid)
            if session is None:
                return False
        if transcription_sid and not session.stream_sid:
            session.stream_sid = transcription_sid

        if event == "transcription-started":
            session.status = "live"
            for track in session.tracks.values():
                if not track.error:
                    track.status = "live"
            self._touch()
            return True

        if event == "transcription-error":
            raw_track = str(form.get("Track", "")).strip()
            target_tracks = ([TRACK_MAP[raw_track]] if raw_track in TRACK_MAP else list(TRACKS))
            for name in target_tracks:
                track = session.tracks[name]
                track.status = "failed"
                track.error = "provider-error"
                track.interim = ""
                if self.on_failure is not None:
                    try:
                        self.on_failure(call_sid, name)
                    except Exception:
                        pass
            self._touch()
            return True

        if event == "transcription-stopped":
            self.finish(call_sid, "transcription-stopped")
            return True

        # transcription-content
        raw_track = str(form.get("Track", "inbound_track")).strip()
        track_name = TRACK_MAP.get(raw_track)
        if track_name is None:
            raise ValueError("Unknown transcription track")
        raw_data = form.get("TranscriptionData")
        if not isinstance(raw_data, str) or len(raw_data.encode("utf-8")) > 65_536:
            raise ValueError("Invalid transcription payload")
        try:
            payload = json.loads(raw_data)
        except (ValueError, TypeError):
            raise ValueError("Invalid transcription JSON") from None
        if not isinstance(payload, dict):
            raise ValueError("Invalid transcription JSON object")
        text = payload.get("transcript", "")
        if not isinstance(text, str) or len(text) > MAX_TEXT:
            raise ValueError("Invalid transcript text")
        text = text.strip()
        confidence = payload.get("confidence", 1.0)
        if confidence is None:
            confidence = 1.0
        if (type(confidence) not in (int, float) or not math.isfinite(confidence)
                or not 0 <= confidence <= 1):
            raise ValueError("Invalid transcript confidence")
        final_flag = str(form.get("Final", "false")).strip().lower()
        if final_flag not in {"true", "false"}:
            raise ValueError("Invalid Final flag")
        is_final = final_flag == "true"
        sequence = str(form.get("SequenceId", "")).strip()

        track = session.tracks[track_name]
        elapsed_ms = max(0, int((time.monotonic() - session.started_mono) * 1000))
        timestamp_ms = _parse_timestamp_ms(form.get("Timestamp"), session.started_at, elapsed_ms)
        start_ms = max(track.last_end_ms, min(timestamp_ms, self.settings.media_max_seconds * 1000))
        end_ms = max(start_ms, min(timestamp_ms, self.settings.media_max_seconds * 1000))

        if is_final:
            if sequence:
                dedupe_key = (track_name, sequence)
                if dedupe_key in session.seen_sequences:
                    return True
                session.seen_sequences.add(dedupe_key)
            track.interim = ""
            if text:
                if (len(session.segments) >= MAX_SEGMENTS
                        or session.text_chars + len(text) > MAX_SESSION_TEXT):
                    track.status = "failed"
                    track.error = "transcript-limit"
                    self._touch()
                    return True
                segment = {
                    "id": f"{track_name}-{len(session.segments)}",
                    "track": track_name,
                    "start_ms": start_ms,
                    "end_ms": end_ms,
                    "text": text,
                    "confidence": float(confidence),
                }
                session.segments.append(segment)
                session.text_chars += len(text)
                track.last_end_ms = end_ms
                self._touch()
                self._notify_segment(call_sid, segment, True)
            else:
                self._touch()
        else:
            if track.interim != text:
                track.interim = text
                self._touch()
                if text:
                    self._notify_segment(
                        call_sid,
                        {"track": track_name, "text": text, "start_ms": start_ms, "end_ms": end_ms},
                        False,
                    )
        return True

    def record_voicemail_transcript(
        self,
        call_sid: str,
        *,
        text: str,
        status: str,
        transcription_sid: str = "",
        recording_sid: str = "",
    ) -> bool:
        """Persist a signed Twilio <Record transcribe='true'> voicemail transcript."""
        if not self.enabled or self.closed or not SID.fullmatch(call_sid):
            return False
        if transcription_sid and not STREAM_OR_TRANSCRIPTION_SID.fullmatch(transcription_sid):
            raise ValueError("Invalid transcription SID")
        if status not in {"completed", "failed"}:
            raise ValueError("Invalid voicemail transcription status")
        clean_text = (text or "").strip() if isinstance(text, str) else ""
        if len(clean_text) > MAX_TEXT:
            clean_text = clean_text[:MAX_TEXT]

        live_session = self.sessions.pop(call_sid, None)
        if live_session is not None:
            live_session.finishing = True
            for track in live_session.tracks.values():
                track.finishing = True
                track.interim = ""
                if not track.error:
                    track.status = "completed"
            live_session.ended_at = live_session.ended_at or now()
            live_session.status = "completed"
            live_session.finish_reason = "voicemail-transcribed"
            existing = self._document(live_session)
        else:
            existing = next(
                (copy.deepcopy(item) for item in self.history if item["call_sid"] == call_sid),
                None,
            ) or self.get_saved_call(call_sid)
        timestamp = now()
        if existing is not None:
            document = existing
            if transcription_sid and not document.get("stream_sid"):
                document["stream_sid"] = transcription_sid
            document["ended_at"] = document.get("ended_at") or timestamp
            if status == "completed" and clean_text:
                existing_texts = {seg.get("text") for seg in document.get("segments", [])}
                if clean_text not in existing_texts and len(document["segments"]) < MAX_SEGMENTS:
                    last_end = max((seg.get("end_ms", 0) for seg in document["segments"]), default=0)
                    document["segments"].append({
                        "id": f"voicemail-{len(document['segments'])}",
                        "track": "inbound",
                        "start_ms": last_end,
                        "end_ms": last_end,
                        "text": clean_text,
                        "confidence": 1.0,
                    })
                document["tracks"]["inbound"]["status"] = "completed"
                document["tracks"]["inbound"]["error"] = ""
                if document["status"] == "failed":
                    document["status"] = "completed"
            elif status == "failed" and not document.get("segments"):
                document["status"] = "failed"
                document["tracks"]["inbound"]["status"] = "failed"
                document["tracks"]["inbound"]["error"] = "provider-error"
        else:
            segments = []
            if status == "completed" and clean_text:
                segments.append({
                    "id": "voicemail-0",
                    "track": "inbound",
                    "start_ms": 0,
                    "end_ms": 0,
                    "text": clean_text,
                    "confidence": 1.0,
                })
            inbound_status = "completed" if status == "completed" else "failed"
            inbound_error = "" if status == "completed" else "provider-error"
            document = {
                "schema_version": 1,
                "provider": "twilio",
                "model": "twilio-record",
                "call_sid": call_sid,
                "stream_sid": transcription_sid,
                "started_at": timestamp,
                "ended_at": timestamp,
                "status": "completed" if status == "completed" else "failed",
                "finish_reason": "voicemail-transcribed",
                "storage_error": "",
                "tracks": {
                    "inbound": {
                        "meaning": MEANINGS["inbound"],
                        "status": inbound_status,
                        "error": inbound_error,
                        "interim": "",
                    },
                    "outbound": {
                        "meaning": MEANINGS["outbound"],
                        "status": "completed",
                        "error": "",
                        "interim": "",
                    },
                },
                "segments": segments,
            }

        self._persist_document(document)
        self._upsert_history(document)
        self.seen.append(call_sid)
        self._touch()
        return True

    def finish(self, call_sid: str, reason: str = "call-ended") -> None:
        session = self.sessions.pop(call_sid, None)
        if session is None or session.finishing:
            return
        session.finishing = True
        session.finish_reason = reason if reason in FINISH_REASONS else "capture-ended"
        failed = sum(bool(track.error) for track in session.tracks.values())
        for track in session.tracks.values():
            track.finishing = True
            track.interim = ""
            if not track.error:
                track.status = "completed"
        session.status = "failed" if failed == 2 else "partial" if failed else "completed"
        if session.finish_reason not in {"call-ended", "stream-stopped", "transcription-stopped"} and not failed:
            session.status = "partial"
        session.ended_at = now()
        document = self._document(session)
        self._persist_document(document)
        self._upsert_history(document)
        self._touch()

    def _upsert_history(self, document: dict) -> None:
        self.history = [item for item in self.history if item["call_sid"] != document["call_sid"]]
        self.history.insert(0, document)
        self.history = self.history[:storage.MAX_HISTORY]

    def _persist_document(self, document: dict) -> None:
        path = getattr(self.settings, "transcript_storage_dir", "")
        if not path:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            try:
                storage.save(path, document)
            except (OSError, ValueError):
                document["storage_error"] = "storage-failed"
            return

        call_sid = document["call_sid"]
        previous = self._last_write.get(call_sid)
        snapshot = copy.deepcopy(document)

        async def _save():
            if previous is not None:
                await asyncio.gather(previous, return_exceptions=True)
            try:
                await asyncio.to_thread(storage.save, path, snapshot)
            except (OSError, ValueError):
                document["storage_error"] = "storage-failed"
                self._touch()

        task = loop.create_task(_save(), name="save-transcript")
        self.storage_tasks.add(task)
        self._last_write[call_sid] = task

        def _done(finished):
            self._storage_done(finished)
            if self._last_write.get(call_sid) is finished:
                self._last_write.pop(call_sid, None)

        task.add_done_callback(_done)

    def _storage_done(self, task):
        self.storage_tasks.discard(task)
        if not task.cancelled():
            task.exception()

    def _document(self, session: _Session) -> dict:
        return {
            "schema_version": 1,
            "provider": session.provider,
            "model": session.model,
            "call_sid": session.call_sid,
            "stream_sid": session.stream_sid,
            "started_at": session.started_at,
            "ended_at": session.ended_at,
            "status": session.status,
            "finish_reason": session.finish_reason,
            "storage_error": session.storage_error,
            "tracks": {
                name: {
                    "meaning": MEANINGS[name],
                    "status": track.status,
                    "error": track.error,
                    "interim": track.interim,
                }
                for name, track in session.tracks.items()
            },
            "segments": sorted(session.segments, key=lambda item: (item["start_ms"], item["id"])),
        }

    def snapshot(self) -> dict:
        live = [self._document(session) for session in reversed(list(self.sessions.values()))]
        return copy.deepcopy({
            "enabled": self.enabled,
            "provider": "twilio",
            "model": self.model,
            "revision": self.revision,
            "storage_error": self.storage_error,
            "sessions": live + self.history[:storage.MAX_HISTORY],
        })

    async def close(self):
        self.closed = True
        for sid in list(self.sessions):
            self.finish(sid, "server-shutdown")
        if self.storage_tasks:
            await asyncio.wait(list(self.storage_tasks), timeout=STORE_SECONDS)

    def _valid_history(self, document: dict) -> bool:
        try:
            if (document.get("schema_version") != 1
                    or document.get("provider") not in {"twilio", "deepgram"}
                    or not SID.fullmatch(document["call_sid"])
                    or (document.get("stream_sid", "")
                        and not STREAM_OR_TRANSCRIPTION_SID.fullmatch(document["stream_sid"]))
                    or document["status"] not in {"completed", "partial", "failed"}
                    or not isinstance(document["model"], str) or len(document["model"]) > 100
                    or not isinstance(document["finish_reason"], str) or len(document["finish_reason"]) > 100
                    or document["storage_error"] not in {"", "storage-failed"}):
                return False
            for name in ("started_at", "ended_at"):
                if len(document[name]) > 40:
                    return False
                datetime.fromisoformat(document[name])
            for name in TRACKS:
                track = document["tracks"][name]
                if (track["meaning"] != MEANINGS[name] or track["status"] not in {"completed", "failed"}
                        or track["error"] not in ERRORS | {""} or track["interim"] != ""):
                    return False
            segments = document["segments"]
            if not isinstance(segments, list) or len(segments) > MAX_SEGMENTS:
                return False
            chars = 0
            for segment in segments:
                if (segment["track"] not in TRACKS or not isinstance(segment["text"], str)
                        or len(segment["text"]) > MAX_TEXT or not isinstance(segment["id"], str)
                        or len(segment["id"]) > 40 or type(segment["start_ms"]) is not int
                        or type(segment["end_ms"]) is not int
                        or not 0 <= segment["start_ms"] <= segment["end_ms"] <= 3_600_000
                        or type(segment["confidence"]) not in (int, float)
                        or not math.isfinite(segment["confidence"])
                        or not 0 <= segment["confidence"] <= 1):
                    return False
                if segment.get("source") == "agent":
                    if (segment["track"] != "outbound"
                            or not isinstance(segment.get("speaker"), str)
                            or not 1 <= len(segment["speaker"]) <= 80
                            or any(ord(c) < 32 for c in segment["speaker"])
                            or segment.get("delivery") not in {"played", "interrupted"}):
                        return False
                chars += len(segment["text"])
            return chars <= MAX_SESSION_TEXT
        except (KeyError, TypeError, ValueError, OverflowError, AttributeError):
            return False
