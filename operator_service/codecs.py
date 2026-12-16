"""Provider media helpers: base64 framing, track checks, and audio mixing.

Nothing here awaits anything, so framing and mixing can be tested without a
provider or socket. Every frame lasts 20 ms: Twilio carries 160 μ-law bytes;
Telnyx carries 640 bytes of mono 16 kHz PCM. No frame carries a WAV header.
"""

from __future__ import annotations

import base64
import binascii
import math
import struct
from dataclasses import dataclass

from voice_stack.audio import FRAME_BYTES, SAMPLE_RATE, SILENCE
from voice_stack.audio import pcm16_to_ulaw, ulaw_to_pcm16

MEDIA_ENCODING = "audio/x-mulaw"
INBOUND_TRACKS = frozenset({"inbound", "inbound_track"})
OUTBOUND_TRACKS = frozenset({"outbound", "outbound_track"})
MAX_PAYLOAD_BYTES = 8_000
MAX_PAYLOAD_CHARS = MAX_PAYLOAD_BYTES * 4 // 3 + 4
MAX_TONE_MS = 5_000
TONE_AMPLITUDE = 8_000
SILENCE_FRAME = bytes([SILENCE]) * FRAME_BYTES
# μ-law has no true zero: 0xff is +0 and 0x7f is −0.
_SILENT_CODES = frozenset({SILENCE, 0x7F})


@dataclass(frozen=True)
class AudioFormat:
    """The router's native audio, independent of a carrier's wire endianness.

    Telnyx L16 is normalized at its gateway to little-endian PCM. Keeping this
    format through the router and browser preserves its 16 kHz bandwidth.
    Legacy speech observers may explicitly request an 8 kHz μ-law copy.
    """

    encoding: str
    sample_rate: int
    sample_width: int
    browser_encoding: str
    output_format: str
    silence_byte: int

    @property
    def frame_bytes(self):
        return self.sample_rate * self.sample_width // 50

    @property
    def silence(self):
        return bytes([self.silence_byte]) * self.frame_bytes

    @property
    def bytes_per_second(self):
        return self.sample_rate * self.sample_width

    def iter_frames(self, audio: bytes, *, pad=True):
        if not isinstance(audio, bytes) or len(audio) % self.sample_width:
            raise ValueError("Audio must contain whole samples in the session format.")
        for offset in range(0, len(audio), self.frame_bytes):
            frame = audio[offset:offset + self.frame_bytes]
            if pad and len(frame) < self.frame_bytes:
                frame += bytes([self.silence_byte]) * (self.frame_bytes - len(frame))
            yield frame

    def mix(self, first: bytes, second: bytes):
        return mix_pcm16(first, second) if self.sample_width == 2 else mix_ulaw(first, second)

    def observer_ulaw(self, audio: bytes):
        """A separate narrowband copy for existing transcription/detection."""
        if self.sample_width == 1:
            return audio
        if not isinstance(audio, bytes) or len(audio) % 4:
            raise ValueError("16 kHz audio must contain pairs of complete PCM samples.")
        # Average adjacent samples before decimation instead of discarding one.
        pcm = b"".join(struct.pack("<h", (left + right) // 2)
                       for left, right in struct.iter_unpack("<hh", audio))
        return pcm16_to_ulaw(pcm)

    def ringback(self):
        if self.sample_width == 1:
            return ringback_pattern()
        def tone(milliseconds):
            return b"".join(struct.pack("<h", int(TONE_AMPLITUDE * math.sin(
                2 * math.pi * 440 * index / self.sample_rate)))
                for index in range(self.sample_rate * milliseconds // 1000))
        def quiet(milliseconds):
            return bytes(self.bytes_per_second * milliseconds // 1000)
        return tone(300) + quiet(200) + tone(300) + quiet(3400)


TWILIO_AUDIO = AudioFormat(MEDIA_ENCODING, SAMPLE_RATE, 1, "ulaw", "ulaw_8000", SILENCE)
TELNYX_AUDIO = AudioFormat("audio/x-l16", 16_000, 2, "pcm_s16le", "pcm_16000", 0)


def audio_format_for_provider(provider="twilio"):
    if provider == "telnyx":
        return TELNYX_AUDIO
    if provider == "twilio":
        return TWILIO_AUDIO
    raise ValueError("Unknown call provider.")


def valid_media_format(media_format, audio_format=TWILIO_AUDIO) -> bool:
    """A gateway must hand us the session's exact mono media format."""
    if not isinstance(media_format, dict):
        return False
    sample_rate = media_format.get("sampleRate")
    return (media_format.get("encoding") == audio_format.encoding
            and media_format.get("channels") == 1
            and not isinstance(sample_rate, bool)
            and sample_rate == audio_format.sample_rate)


def decode_payload(payload, *, max_bytes=MAX_PAYLOAD_BYTES) -> bytes:
    """Decode one ``media.payload``; anything malformed raises instead of flowing."""
    if not isinstance(payload, str) or len(payload) > max_bytes * 4 // 3 + 4 or len(payload) % 4:
        raise ValueError("Media payload must be bounded, padded base64 text.")
    try:
        audio = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("Media payload is not valid base64.") from None
    if len(audio) > max_bytes:
        raise ValueError("Media payload is longer than one audio message.")
    return audio


def inbound_frames(message, audio_format=TWILIO_AUDIO) -> tuple[bytes, ...]:
    """Normalize one gateway ``media`` event into complete 20 ms frames."""
    media = message.get("media") if isinstance(message, dict) else None
    if not isinstance(media, dict):
        raise ValueError("Media event has no media object.")
    track = media.get("track", "inbound")
    if not isinstance(track, str) or track in OUTBOUND_TRACKS or (track and track not in INBOUND_TRACKS):
        # Only the speaker's own input is routed: forwarding the far end's
        # playback back to it would build a feedback loop.
        raise ValueError("Unexpected media track.")
    audio = decode_payload(media.get("payload"), max_bytes=audio_format.bytes_per_second)
    # Twilio's first packet can carry an empty payload, and a jittered packet
    # can carry more than one frame.
    return () if not audio else tuple(audio_format.iter_frames(audio))


def media_message(destination_stream_sid: str, frame: bytes) -> dict:
    """One outbound media message for the destination leg's own Stream SID."""
    return {"event": "media", "streamSid": destination_stream_sid,
            "media": {"payload": base64.b64encode(frame).decode("ascii")}}


def clear_message(stream_sid: str) -> dict:
    """Ask Twilio to drop audio it has already buffered for that stream."""
    return {"event": "clear", "streamSid": stream_sid}


def mark_message(stream_sid: str, name: str) -> dict:
    """Label the end of a spoken phrase so playback can be confirmed later."""
    return {"event": "mark", "streamSid": stream_sid, "mark": {"name": name}}


def is_silence(frame: bytes) -> bool:
    return bool(frame) and not set(frame) - _SILENT_CODES


def mix_ulaw(first: bytes, second: bytes) -> bytes:
    """Mix two μ-law frames of equal length, halving each only when both speak.

    The owner's monitor mix decodes both directions to signed 16-bit PCM,
    halves them, adds with saturation, and re-encodes. Two simultaneous
    streams are never concatenated: that would double playback duration.
    """
    if len(first) != len(second):
        raise ValueError("Mixed frames must be the same length.")
    if is_silence(second):
        return first
    if is_silence(first):
        return second
    mixed = bytearray()
    for (left,), (right,) in zip(struct.iter_unpack("<h", ulaw_to_pcm16(first)),
                                 struct.iter_unpack("<h", ulaw_to_pcm16(second))):
        total = (left >> 1) + (right >> 1)
        total = 32767 if total > 32767 else (-32768 if total < -32768 else total)
        mixed += struct.pack("<h", total)
    return pcm16_to_ulaw(bytes(mixed))


def mix_pcm16(first: bytes, second: bytes) -> bytes:
    """Mix signed little-endian PCM without narrowing its sample rate."""
    if len(first) != len(second) or len(first) % 2:
        raise ValueError("Mixed PCM frames must contain the same number of whole samples.")
    if not any(second):
        return first
    if not any(first):
        return second
    return b"".join(struct.pack("<h", (left >> 1) + (right >> 1))
                    for (left,), (right,) in zip(struct.iter_unpack("<h", first),
                                               struct.iter_unpack("<h", second)))


def tone_ulaw(frequency: float = 440.0, milliseconds: int = 250,
              amplitude: float = TONE_AMPLITUDE) -> bytes:
    """A pure sine as μ-law, for private cues that need no provider or file."""
    if not 100 <= frequency <= 3400:
        raise ValueError("Cue tone frequency must be between 100 and 3400 Hz.")
    if type(milliseconds) is not int or not 1 <= milliseconds <= MAX_TONE_MS:
        raise ValueError("Cue tone duration must be between 1 and 5000 milliseconds.")
    if not 0 <= amplitude <= 16000:
        raise ValueError("Cue tone amplitude must be between 0 and 16000.")
    samples = SAMPLE_RATE * milliseconds // 1000
    step = 2 * math.pi * frequency / SAMPLE_RATE
    pcm = b"".join(struct.pack("<h", int(amplitude * math.sin(step * index)))
                   for index in range(samples))
    return pcm16_to_ulaw(pcm)


def silence_ulaw(milliseconds: int) -> bytes:
    if type(milliseconds) is not int or not 0 <= milliseconds <= MAX_TONE_MS:
        raise ValueError("Silence must be between 0 and 5000 milliseconds.")
    return bytes([SILENCE]) * (SAMPLE_RATE * milliseconds // 1000)


def ringback_pattern() -> bytes:
    """The owner's private cue while the remote leg is dialing.

    Exactly 210 frames (4.2 seconds) so the cue loop can pace it frame by frame.
    """
    return (tone_ulaw(440.0, 300) + silence_ulaw(200)
            + tone_ulaw(440.0, 300) + silence_ulaw(3400))
