"""Shared fixtures and fakes for focused Twilio transcription checks."""

import asyncio
from types import SimpleNamespace

ACCOUNT = "AC" + "a" * 32


def settings(path, **changes):
    return SimpleNamespace(**(dict(
        transcription_enabled=True,
        twilio_transcription_engine="google",
        twilio_transcription_language="en-US",
        transcript_storage_dir=str(path),
        media_max_seconds=1800,
        account_sid=ACCOUNT,
        media_capture_enabled=True,
        media_storage_dir=str(path / "audio"),
    ) | changes))


async def until(predicate, timeout=2):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.005)
