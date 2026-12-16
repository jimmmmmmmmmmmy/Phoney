"""Preserve private Telnyx native voicemail before its signed URL expires."""

from __future__ import annotations

import asyncio
import io
import os
import re
import tempfile
import wave
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .gateway import virtual_sid


def recording_path(settings, recording_sid):
    directory = getattr(settings, "voicemail_storage_dir", "")
    if (not directory or not Path(directory).is_absolute()
            or not isinstance(recording_sid, str) or not re.fullmatch(r"RE[0-9a-f]{32}", recording_sid)):
        return None
    return Path(directory) / "telnyx-audio" / (recording_sid + ".wav")


def maximum_bytes(settings):
    return (int(settings.voicemail_max_seconds) + 5) * 96_000 + 65_536


def validate_wav(data, settings):
    if not isinstance(data, bytes) or len(data) > maximum_bytes(settings):
        raise ValueError("Invalid Telnyx recording size")
    try:
        with wave.open(io.BytesIO(data)) as wav:
            if (wav.getnchannels() != 1 or wav.getsampwidth() != 2
                    or not 8000 <= wav.getframerate() <= 48000
                    or wav.getcomptype() != "NONE"
                    or wav.getnframes() > (settings.voicemail_max_seconds + 5) * wav.getframerate()
                    or wav.getnframes() < 1):
                raise ValueError("Invalid Telnyx recording format")
    except (wave.Error, EOFError):
        raise ValueError("Invalid Telnyx recording audio") from None


def read_recording(settings, recording_sid):
    path = recording_path(settings, recording_sid)
    if path is None:
        raise ValueError("Unknown Telnyx recording")
    with path.open("rb") as audio:
        data = audio.read(maximum_bytes(settings) + 1)
    validate_wav(data, settings)
    return data


def _write_recording(settings, recording_sid, data):
    path = recording_path(settings, recording_sid)
    if path is None:
        raise ValueError("Telnyx voicemail storage is not configured")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".recording-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as audio:
            audio.write(data)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


async def preserve_recording(settings, call, payload, *, transport=None):
    """Only the verified recording.saved payload can provide this private URL.

    Downloads carry no API Authorization, never follow redirects, and accept
    HTTPS object-storage URLs from Telnyx or Amazon S3. Public/customer supplied
    recording URLs are deliberately ignored.
    """
    urls = payload.get("recording_urls")
    url = urls.get("wav") if isinstance(urls, dict) else None
    if not isinstance(url, str) or len(url) > 8192:
        raise ValueError("Missing Telnyx WAV recording URL")
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    if (parsed.scheme != "https" or parsed.username or parsed.password or parsed.fragment
            or parsed.port not in {None, 443}
            or not (host == "telnyx.com" or host.endswith(".telnyx.com")
                    or host == "s3.amazonaws.com" or host.endswith(".s3.amazonaws.com")
                    or re.fullmatch(r"(?:[a-z0-9.-]+\.)?s3[.-][a-z0-9-]+\.amazonaws\.com", host))):
        raise ValueError("Unexpected Telnyx recording host")
    data = bytearray()
    async with httpx.AsyncClient(timeout=15, follow_redirects=False, transport=transport) as client:
        async with client.stream("GET", url) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > maximum_bytes(settings):
                    raise ValueError("Telnyx recording is too large")
    audio = bytes(data)
    validate_wav(audio, settings)
    recording_sid = virtual_sid(call.leg_id, "RE")
    await asyncio.to_thread(_write_recording, settings, recording_sid, audio)
    return recording_sid
