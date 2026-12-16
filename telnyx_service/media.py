"""Normalize authenticated Telnyx WebSockets without changing wideband PCM.

Telnyx's own realtime-ai-demo verifies its WebSocket L16 payloads are PCM16
little endian. Keep those samples intact, including frequencies above 4 kHz.
"""

from __future__ import annotations

import base64
import binascii
import json

from .gateway import virtual_sid

MAX_MESSAGE_BYTES = 48_000


class TelnyxMediaSocket:
    def __init__(self, websocket, settings, call, *, generation, token):
        self.websocket, self.settings, self.call = websocket, settings, call
        self.generation, self.token = generation, token
        self.stream_id = ""
        self._last_timestamp = None
        self._last_samples = 0
        self._last_chunk = None
        self._clock_divisor = None
        self._media_timestamp_ms = 0.0
        self._has_media = False

    @staticmethod
    def _counter(value):
        if type(value) is int and 0 <= value <= 0xFFFFFFFF:
            return value
        if (isinstance(value, str) and value.isascii() and value.isdecimal()
                and len(value) <= 10 and int(value) <= 0xFFFFFFFF):
            return int(value)
        raise ValueError("Invalid Telnyx media counter")

    def _media_clock(self, media):
        """Convert observed L16 sample clocks or millisecond clocks to ms.

        L16 streams can advance their timestamp by 320 for a 20 ms packet.
        The shared router expects milliseconds. Confirm the clock against
        complete PCM samples and packet counters before using its deltas;
        an unconfirmed clock follows audio duration instead of adding gaps.
        """
        try:
            audio = base64.b64decode(media.get("payload"), validate=True)
        except (ValueError, TypeError, binascii.Error):
            raise ValueError("Invalid Telnyx media payload") from None
        if len(audio) % 2:
            raise ValueError("Incomplete Telnyx PCM sample")
        samples = len(audio) // 2
        timestamp = self._counter(media["timestamp"]) if "timestamp" in media else None
        chunk = self._counter(media["chunk"]) if "chunk" in media else None
        if self._has_media:
            packets = (chunk - self._last_chunk if chunk is not None
                       and self._last_chunk is not None and chunk > self._last_chunk else 1)
            expected_samples = self._last_samples * packets
            delta = None
            if timestamp is not None and self._last_timestamp is not None:
                delta = timestamp - self._last_timestamp
                if delta < 0 and self._last_timestamp >= 0xF0000000 and timestamp <= 0x0FFFFFFF:
                    delta += 0x100000000  # The RTP sample clock can wrap.
            if self._clock_divisor is None and delta is not None and expected_samples:
                if delta == expected_samples:
                    self._clock_divisor = 16
                elif delta * 16 == expected_samples:
                    self._clock_divisor = 1
            if self._clock_divisor is not None and delta is not None and delta > 0:
                elapsed_ms = delta / self._clock_divisor
            else:
                elapsed_ms = expected_samples / 16
            # Telephone streams deliver silence continuously. A giant clock
            # jump is malformed, and must not allocate hours of WAV padding.
            if elapsed_ms > 60_000:
                raise ValueError("Invalid Telnyx media clock jump")
            self._media_timestamp_ms += elapsed_ms
        self._has_media = True
        self._last_timestamp, self._last_samples, self._last_chunk = timestamp, samples, chunk
        return str(int(self._media_timestamp_ms))

    async def accept(self):
        await self.websocket.accept()

    async def close(self, code=1000):
        await self.websocket.close(code=code)

    async def receive(self):
        message = await self.websocket.receive()
        if message.get("type") != "websocket.receive":
            return message
        raw = message.get("text")
        if not isinstance(raw, str) or len(raw.encode()) > MAX_MESSAGE_BYTES:
            return {"type": "websocket.receive", "text": "{}"}
        try:
            event = json.loads(raw)
            normalized = self.normalize(event)
        except (ValueError, TypeError, AttributeError):
            normalized = {}
        return {"type": "websocket.receive", "text": json.dumps(normalized, separators=(",", ":"))}

    def normalize(self, event):
        if not isinstance(event, dict):
            raise ValueError("Invalid Telnyx event")
        kind = event.get("event")
        if kind == "connected":
            return {"event": "connected"}
        stream_id = event.get("stream_id")
        if kind == "start":
            start = event.get("start")
            if (self.stream_id or not isinstance(start, dict)
                    or start.get("call_control_id") != self.call.control_id):
                raise ValueError("Telnyx call mismatch")
            media_format = start.get("media_format")
            if (not isinstance(media_format, dict) or media_format.get("encoding") != "L16"
                    or type(media_format.get("sample_rate")) is not int
                    or media_format["sample_rate"] != 16000 or media_format.get("channels") != 1):
                # A narrowband downgrade must be visible; never reinterpret it
                # as 16 kHz PCM and deliver garbled or misleading audio.
                raise ValueError("Telnyx did not negotiate mono L16 16 kHz")
            stream_sid = virtual_sid(stream_id, "MZ")
            self.stream_id = stream_id
            self.call.stream_id = stream_id
            return {"event": "start", "start": {
                "accountSid": self.settings.account_sid, "callSid": self.call.sid,
                "streamSid": stream_sid, "customParameters": {
                    "generation": self.generation, "token": self.token},
                "mediaFormat": {"encoding": "audio/x-l16", "sampleRate": 16000, "channels": 1}}}
        if not self.stream_id or stream_id != self.stream_id:
            raise ValueError("Telnyx stream mismatch")
        stream_sid = virtual_sid(self.stream_id, "MZ")
        normalized = {"event": kind, "streamSid": stream_sid,
                      "sequenceNumber": str(event.get("sequence_number", ""))}
        if kind == "media":
            media = event.get("media")
            if not isinstance(media, dict):
                raise ValueError("Missing Telnyx media")
            normalized["media"] = dict(media)
            normalized["media"]["timestamp"] = self._media_clock(media)
        elif kind == "mark":
            normalized["mark"] = event.get("mark")
        elif kind == "stop":
            normalized["stop"] = event.get("stop")
        elif kind == "dtmf":
            # Signed Call Control DTMF is the source of keypad commands. The
            # same digit can appear over WebSocket; forwarding both would turn
            # a single #1 into duplicate or malformed operator commands.
            normalized = {"event": "connected"}
        else:
            raise ValueError("Unknown Telnyx media event")
        return normalized

    async def send_json(self, event):
        kind = event.get("event")
        if kind not in {"media", "mark", "clear"} or not self.stream_id:
            raise ValueError("Invalid Telnyx output event")
        if event.get("streamSid") != virtual_sid(self.stream_id, "MZ"):
            raise ValueError("Telnyx output stream mismatch")
        # Telnyx commands identify the socket itself; the wire API accepts
        # event/media/mark and does not use Twilio's streamSid field.
        output = {"event": kind}
        if kind in {"media", "mark"}:
            output[kind] = event[kind]
        await self.websocket.send_json(output)
