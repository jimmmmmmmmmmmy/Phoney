"""Native Telnyx PCM must survive routing, synthesis, and browser playback."""

import asyncio
import base64
import math
import shutil
import struct
import subprocess
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from operator_service.audio import CallRouter, OutputChannel
from operator_service.codecs import TELNYX_AUDIO, TWILIO_AUDIO, inbound_frames, valid_media_format
from operator_service.runtime import DialogueRun, voicemail_greeting_audio
from operator_service.sessions import OWNER, PREPARING, REMOTE
from operator_service.sessions import OperatorRejected
from support.dashboard_browser_audio_ui import run_audio


def pcm_tone(frequency=5000, samples=320):
    return b"".join(struct.pack("<h", int(12000 * math.sin(2 * math.pi * frequency * i / 16000)))
                    for i in range(samples))


def test_hd_format_is_exact_and_preserves_samples_above_phone_bandwidth():
    frame = pcm_tone()
    media_format = {"encoding": "audio/x-l16", "sampleRate": 16000, "channels": 1}
    assert valid_media_format(media_format, TELNYX_AUDIO)
    assert not valid_media_format(media_format)
    assert not valid_media_format({**media_format, "sampleRate": 8000}, TELNYX_AUDIO)
    event = {"event": "media", "media": {"payload": base64.b64encode(frame * 2).decode()}}
    assert inbound_frames(event, TELNYX_AUDIO) == (frame, frame)
    event["media"]["payload"] = base64.b64encode(frame + b"\x01").decode()
    with pytest.raises(ValueError, match="whole samples"):
        inbound_frames(event, TELNYX_AUDIO)
    assert len(TELNYX_AUDIO.observer_ulaw(frame)) == 160
    assert TELNYX_AUDIO.silence == bytes(640)
    assert TWILIO_AUDIO.silence == b"\xff" * 160
    assert len(tuple(TELNYX_AUDIO.iter_frames(TELNYX_AUDIO.ringback()))) == 210


def test_hd_human_relay_and_monitor_mix_keep_the_native_pcm():
    observed = []
    controller = SimpleNamespace(relay_ready=lambda _: True,
        on_audio=lambda sid, role, frame: observed.append((role, frame)))
    router = CallRouter("call", controller, provider="telnyx")
    for role, channel in router.channels.items():
        channel._socket = object()
        channel.stream_sid = role
    frame = pcm_tone()
    assert router.forward(REMOTE, frame)
    owner_audio = router.channels[OWNER]._take()
    assert base64.b64decode(owner_audio["media"]["payload"]) == frame
    assert observed == [(REMOTE, frame)]
    assert router.send_agent((frame,)) == 1
    assert base64.b64decode(router.channels[REMOTE]._take()["media"]["payload"]) == frame
    with pytest.raises(ValueError, match="complete frames"):
        router.send_agent((b"\xff" * 160,))
    mixed = TELNYX_AUDIO.mix(struct.pack("<h", 20000) * 320, struct.pack("<h", -10000) * 320)
    assert mixed == struct.pack("<h", 5000) * 320
    silence_channel = OutputChannel(OWNER, TELNYX_AUDIO)
    assert silence_channel._take() is None, "An idle writer must not insert generated silence"


def test_rejected_second_stream_cannot_detach_authenticated_audio():
    async def check():
        stopped = []
        detached = []
        async def stop(*args):
            stopped.append(args)
        async def reject(*args):
            raise OperatorRejected("duplicate-binding")
        async def detach(*args):
            detached.append(args)
        class Socket:
            async def accept(self):
                pass
            async def receive(self):
                return {"type": "websocket.receive", "text": '{"event":"start","start":{}}'}
            async def close(self, code):
                self.code = code
        router = CallRouter("call", SimpleNamespace(stream_stopped=stop), provider="telnyx")
        accepted = object()
        router.channels[REMOTE]._socket = accepted
        socket = Socket()
        await router.serve(socket, REMOTE, SimpleNamespace(bind_stream=reject, detach_socket=detach))
        assert socket.code == 1008
        assert router.channels[REMOTE]._socket is accepted
        assert not detached and not stopped
    asyncio.run(check())


def make_run(provider):
    controller = SimpleNamespace(
        voice=SimpleNamespace(elevenlabs_api_key="test-key", elevenlabs_model="eleven_flash_v2_5", request_timeout=2),
        _remote_revisions={}, _agent_reply_counts={}, _accepted_takeovers={},
        announcement_cache={}, trace=lambda *args, **kwargs: None)
    session = SimpleNamespace(id="call", provider=provider, active=True, reply_epoch=1, mode=PREPARING)
    snapshot = SimpleNamespace(voice_id="a" * 20)
    return DialogueRun(controller, session, snapshot, 1)


def test_hd_speech_asks_elevenlabs_for_real_16k_and_frames_odd_http_chunks():
    async def check():
        run = make_run("telnyx")
        frame = pcm_tone()
        requests = []
        emitted = []
        async def emit(frame, kind, *, role):
            emitted.append(frame)
        run._frame = emit
        phrases = iter(("Hello", None))
        async def next_phrase():
            return next(phrases, None)
        async def play_phrase(phrase, chunks):
            await run._play_chunks_bounded(chunks, kind="agent")
        run._next_phrase, run._phrase = next_phrase, play_phrase
        def respond(request):
            requests.append(request)
            return httpx.Response(200, content=frame)
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            await run._deliver_phrases(http)
        assert emitted == [frame]
        assert requests[0].url.params["output_format"] == "pcm_16000"
        emitted.clear()
        async def chunks():
            yield frame[:13]
            yield frame[13:]
            yield struct.pack("<h", 1234)
        await run._play_chunks_bounded(chunks(), kind="agent")
        assert emitted == [frame, struct.pack("<h", 1234) + bytes(638)]
        async def malformed():
            yield b"\x00"
        with pytest.raises(ValueError, match="whole samples"):
            await run._play_chunks_bounded(malformed(), kind="agent")
    asyncio.run(check())


def test_greeting_cache_never_reuses_narrowband_audio_for_hd(monkeypatch):
    async def check():
        calls = []
        async def fake_speech(*args, output_format, **kwargs):
            calls.append(output_format)
            return b"\xff" * 160 if output_format == "ulaw_8000" else bytes(640)
        monkeypatch.setattr("operator_service.runtime.speech", fake_speech)
        run = make_run("telnyx")
        controller = run.controller
        controller.provider_transport = httpx.MockTransport(lambda _: httpx.Response(200))
        controller.store = SimpleNamespace(spawn=asyncio.create_task)
        controller._voicemail_greeting_tasks = {}
        controller._voicemail_greeting_waiters = {}
        assert len(await voicemail_greeting_audio(controller, run.snapshot)) == 160
        assert len(await voicemail_greeting_audio(controller, run.snapshot, provider="telnyx")) == 640
        assert len(await voicemail_greeting_audio(controller, run.snapshot, provider="telnyx")) == 640
        assert calls == ["ulaw_8000", "pcm_16000"]
        assert len(controller.announcement_cache) == 2
    asyncio.run(check())


def test_hd_browser_capture_playback_and_repeated_keypad_events():
    run_audio(r"""
const audio=await window.DashboardBrowserAudio.prepare();
credentials.audio_format='pcm_s16le';credentials.sample_rate=16000;credentials.frame_bytes=640;
const configurations=[];captures[0].port.postMessage=value=>configurations.push(value);
const socket=await attach(audio);
assert.deepEqual(configurations,[{event:'configure',audio_format:'pcm_s16le',sample_rate:16000}]);
captures[0].port.onmessage({data:new Uint8Array(160).buffer});
assert.equal(socket.sent.length,1,'Discard a frame captured before format selection');
const pcm=new Uint8Array(640);
const view=new DataView(pcm.buffer);view.setInt16(0,12000,true);view.setInt16(2,-16000,true);
captures[0].port.onmessage({data:pcm.buffer});
assert.equal(atob(socket.sent[1].media.payload).length,640);
socket.receive({event:'media',media:{payload:btoa(String.fromCharCode(...pcm))}});
assert.equal(played[0].buffer.sampleRate,16000);assert.equal(played[0].buffer.length,320);
assert.equal(played[0].buffer.duration,.02);
assert.equal(played[0].buffer.getChannelData(0)[0],12000/32768);
assert.equal(played[0].buffer.getChannelData(0)[1],-16000/32768);
audio.sendDigits('3');audio.sendDigits('3');audio.sendDigits('invalid');
const digits=socket.sent.filter(value=>value.event==='dtmf');
assert.equal(digits.length,2);assert.notEqual(digits[0].sequenceNumber,digits[1].sequenceNumber);
audio.stop();
""")


@pytest.mark.parametrize("device_rate", [44100, 48000])
def test_worklet_generates_exact_16k_pcm_at_real_device_rates(device_rate):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is needed for browser audio tests")
    script = Path(__file__).resolve().parents[1] / "public/dashboard-call-worklet.js"
    harness = f"""
const assert=require('node:assert/strict'),sampleRate={device_rate};
const frames=[];
class AudioWorkletProcessor {{constructor(){{this.port={{postMessage:data=>frames.push(new Uint8Array(data))}};}}}}
let Capture;function registerProcessor(name,type){{Capture=type;}}
"""
    checks = """
const capture=new Capture();
capture.port.onmessage({data:{event:'configure',audio_format:'pcm_s16le',sample_rate:16000}});
const count=sampleRate*.2;
for(let offset=0;offset<count;offset+=128)capture.process([[new Float32Array(Math.min(128,count-offset)).fill(.25)]]);
assert.equal(frames.length,10);assert.ok(frames.every(frame=>frame.length===640));
for(const frame of frames){const view=new DataView(frame.buffer);for(let i=0;i<640;i+=2)assert.equal(view.getInt16(i,true),8192);}
frames.length=0;
const hd=new Capture({processorOptions:{audio_format:'pcm_s16le',sample_rate:16000}});
const tone=Float32Array.from({length:sampleRate/50},(_,i)=>.25*Math.sin(2*Math.PI*5000*i/sampleRate));
hd.process([[tone]]);
assert.equal(frames.length,1);
const view=new DataView(frames[0].buffer);let sine=0,cosine=0;
for(let i=0;i<320;i++){const sample=view.getInt16(i*2,true)/32768;
  sine+=sample*Math.sin(2*Math.PI*5000*i/16000);cosine+=sample*Math.cos(2*Math.PI*5000*i/16000);}
assert.ok(2*Math.hypot(sine,cosine)/320>.15,'Capture must preserve a 5 kHz tone above narrowband bandwidth');
"""
    result = subprocess.run([node, "-e", harness + script.read_text() + checks],
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
