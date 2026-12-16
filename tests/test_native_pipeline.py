"""Focused product and boundary checks; test helpers live in support."""

import asyncio
import io
import json
import os
import wave

from bridge_pipeline import BridgePipeline
from call_details import CallDetailsStore
from call_quality import CallQualityRecorder, MAX_ACTIVE, MAX_WAV_BYTES
from media_capture import CaptureManager
from media_capture.capture import decode_mulaw
from transcription import TranscriptionManager

from support.native_pipeline import CALL, session
from support.transcription import settings, until


def test_native_recording_uses_remote_playback_once_and_keeps_diagnostics_private(tmp_path):
    async def run():
        config = settings(tmp_path)
        config.call_details_storage_dir = str(tmp_path / "details")
        quality = CallQualityRecorder(config)
        transcript = TranscriptionManager(config)
        capture = CaptureManager(config)
        pipeline = BridgePipeline(config, capture, transcript, CallDetailsStore(""), quality=quality)
        call = session()
        caller, owner, mix, bot = (bytes([value]) * 160 for value in (1, 2, 3, 4))
        await pipeline.start(call)
        quality.audio(CALL, "generated", bot, 10, phase="1:reply-1")
        quality.event(CALL, "audio-speech-stats", 40, frames=1, underruns=0,
                      prompt="private prompt", token="private token")
        assert quality.snapshot_live(CALL)["completed"] is False
        pipeline.native_audio(call, "remote", "inbound", caller, 0)
        pipeline.native_audio(call, "remote", "outbound", mix, 0)
        pipeline.native_audio(call, "owner", "inbound", owner, 0)
        pipeline.native_audio(call, "owner", "outbound", caller, 20)
        pipeline.native_audio(call, "agent", "inbound", mix, 20)
        pipeline.output(call, bot, 20, "agent")
        pipeline.native_audio(call, "remote", "outbound", bot, 20)

        await pipeline.end(call)
        await quality.close()
        await until(lambda: transcript.active_count == 0)
        with wave.open(str(tmp_path / "audio" / CALL / "inbound.wav")) as wav:
            assert wav.readframes(wav.getnframes()) == decode_mulaw(caller)
        with wave.open(str(tmp_path / "audio" / CALL / "outbound.wav")) as wav:
            assert wav.readframes(wav.getnframes()) == decode_mulaw(mix + bot)
        diagnostics = quality.snapshot(CALL)
        assert diagnostics["completed"] and diagnostics["audio"]["sent"]["total_bytes"] == 160
        assert "private" not in json.dumps(diagnostics)
        for track in ("generated", "sent"):
            with wave.open(io.BytesIO(quality.read_audio(CALL, track))) as wav:
                assert wav.readframes(wav.getnframes()) == decode_mulaw(bot)
        assert quality.read_audio(CALL, "../../inbound") is None
        assert os.stat(quality.path).st_mode & 0o777 == 0o700
        assert os.stat(quality.path / CALL).st_mode & 0o777 == 0o700
        assert quality.pending_count == 0

        # Diagnostics refuse symlinks and files larger than the captured audio bound.
        original = quality.path / CALL / "sent.wav"
        original.unlink()
        outside = tmp_path / "outside.wav"
        outside.write_bytes(b"private-other-file")
        original.symlink_to(outside)
        assert quality.read_audio(CALL, "sent") is None
        original.unlink()
        with original.open("wb") as output:
            output.truncate(MAX_WAV_BYTES + 1)
        assert quality.read_audio(CALL, "sent") is None

        # Slow saves count against the same buffer limit as active recordings.
        quality.writes.update(object() for _ in range(MAX_ACTIVE))
        quality.start("CA" + "f" * 32)
        assert not quality.calls
        quality.writes.clear()
        await capture.close()
        await transcript.close()

    asyncio.run(run())
