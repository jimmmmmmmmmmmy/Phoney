"""Voice API correctness and signed-boundary checks without placing calls."""

import asyncio
import base64
import json
import io
import time
import uuid
import wave
from types import SimpleNamespace

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI
from fastapi.testclient import TestClient

from operator_service.audio import CallRouter
from operator_service.routes import leg_twiml
from operator_service.sessions import REMOTE
from telnyx_service import TelnyxLegs, register_telnyx_routes
from telnyx_service.gateway import parse_plan, virtual_sid
from telnyx_service.media import TelnyxMediaSocket
from telnyx_service.routes import handle_event
from telnyx_service.security import EventDeduplicator, verify_webhook
from telnyx_service.recordings import preserve_recording, recording_path


def settings():
    return SimpleNamespace(telnyx_api_key="secret", telnyx_number="+15555550123",
        telnyx_connection_id="123456", public_base_url="https://operator.example",
        telnyx_public_key="", account_sid="AC" + "a" * 32, max_call_seconds=1800,
        operator_inbound_enabled=True)


def identifiers():
    return {"call_control_id": "v3:control/identifier", "call_leg_id": str(uuid.uuid4()),
            "call_session_id": str(uuid.uuid4())}


def test_signature_requires_exact_raw_bytes_and_fresh_timestamp():
    key = Ed25519PrivateKey.generate()
    public = base64.b64encode(key.public_key().public_bytes_raw()).decode()
    body = b'{"data": {"event_type": "call.answered"}}'
    stamp = "1800000000"
    signature = base64.b64encode(key.sign(stamp.encode() + b"|" + body)).decode()
    assert verify_webhook(body, stamp, signature, public, now=1800000000)
    assert not verify_webhook(body.replace(b" ", b""), stamp, signature, public, now=1800000000)
    assert not verify_webhook(body, stamp, signature, public, now=1800000301)
    assert not verify_webhook(body, stamp, signature, public, now=1799999699)
    assert not verify_webhook(body, "1e9", signature, public, now=1800000000)
    assert not verify_webhook(body * 6000, stamp, signature, public, now=1800000000)


def test_event_replay_cache_is_bounded_and_detects_conflicts():
    seen = EventDeduplicator(maximum=2, ttl=10)
    assert seen.claim("one", b"event", now=0)
    assert not seen.claim("one", b"event", now=1)
    with pytest.raises(ValueError):
        seen.claim("one", b"different", now=1)
    assert seen.claim("two", b"2", now=1)
    assert seen.claim("three", b"3", now=2)
    assert len(seen.events) == 2
    assert seen.claim("two", b"new", now=20)


def test_dial_issues_one_request_and_starts_true_l16_after_signed_answer():
    calls = []
    ids = identifiers()
    def api(request):
        calls.append((request.method, request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"data": ids if request.url.path == "/v2/calls" else {"result": "ok"}})
    async def run():
        gateway = TelnyxLegs(settings(), transport=httpx.MockTransport(api))
        xml = leg_twiml(settings().public_base_url, "session", "remote", 1, "t" * 32)
        sid = await gateway.create_leg(to="+14155550100", twiml=xml, status_callback="unused")
        assert sid == virtual_sid(ids["call_leg_id"])
        assert len(calls) == 1
        dial = calls[0][2]
        assert dial["from"] == settings().telnyx_number
        assert dial["webhook_url"].endswith("/telnyx/events")
        assert dial["retry_on_timeout"] is False and dial["timeout_secs"] == 25
        assert dial["preferred_codecs"] == "OPUS,AMR-WB,G722,PCMU,PCMA"
        assert "stream_url" not in dial
        call = gateway.get(sid)
        call.status = "in-progress"
        await gateway.advance(call)
        stream = calls[-1][2]
        assert calls[-1][1].endswith("/actions/streaming_start")
        assert stream["stream_bidirectional_mode"] == "rtp"
        assert stream["stream_codec"] == stream["stream_bidirectional_codec"] == "L16"
        assert stream["stream_bidirectional_sampling_rate"] == 16000
        assert stream["stream_bidirectional_target_legs"] == "self"
        assert stream["stream_track"] == "inbound_track"
        assert "/telnyx-media/session/remote/?generation=1&token=" in stream["stream_url"]
        await gateway.advance(call)
        assert len(calls) == 2  # Duplicate answered webhook cannot start again.
    asyncio.run(run())


def test_dial_timeout_never_retries():
    count = 0
    def api(request):
        nonlocal count
        count += 1
        raise httpx.ReadTimeout("unknown dial result", request=request)
    async def run():
        gateway = TelnyxLegs(settings(), transport=httpx.MockTransport(api))
        with pytest.raises(httpx.ReadTimeout):
            await gateway.create_leg(to="+14155550100", status_callback="unused",
                twiml=leg_twiml(settings().public_base_url, "s", "remote", 1, "t" * 32))
    asyncio.run(run())
    assert count == 1


def test_plan_rejects_external_stream_and_unsupported_actions():
    xml = leg_twiml(settings().public_base_url, "s", "remote", 1, "t" * 32)
    with pytest.raises(ValueError):
        parse_plan(xml.replace("operator.example", "attacker.example"), settings().public_base_url)
    with pytest.raises(ValueError):
        parse_plan('<!DOCTYPE Response><Response><Hangup/></Response>', settings().public_base_url)
    with pytest.raises(ValueError):
        parse_plan('<Response><Dial>+14155550100</Dial></Response>', settings().public_base_url)


def test_prompt_finishes_before_stream_and_hangup_waits_for_signed_status():
    requests = []
    def api(request):
        requests.append(request.url.path)
        return httpx.Response(200, json={"data": {"result": "ok"}})
    async def run():
        gateway = TelnyxLegs(settings(), transport=httpx.MockTransport(api))
        call = gateway.bind(identifiers(), parse_plan(
            leg_twiml(settings().public_base_url, "s", "owner", 1, "t" * 32,
                      prompt="Press 1 to connect."), settings().public_base_url))
        call.status = "in-progress"
        await gateway.advance(call)
        assert requests[-1].endswith("/speak")
        assert call.waiting == "call.speak.ended"
        await gateway.advance(call)
        assert len(requests) == 1
        call.waiting = ""
        await gateway.advance(call)
        assert requests[-1].endswith("/streaming_start")
        await gateway.replace_twiml(call.sid, "<Response><Hangup/></Response>")
        assert requests[-1].endswith("/hangup")
        assert call.status == "in-progress"
    asyncio.run(run())


def test_status_false_while_dialing_is_not_a_hangup():
    def api(request):
        return httpx.Response(200, json={"data": {"is_alive": False}})
    async def run():
        gateway = TelnyxLegs(settings(), transport=httpx.MockTransport(api))
        call = gateway.bind(identifiers())
        assert (await gateway.read_status(call.sid))["status"] == "initiated"
    asyncio.run(run())


def test_media_preserves_wideband_samples_and_rejects_narrowband_downgrade():
    gateway = TelnyxLegs(settings())
    call = gateway.bind(identifiers())
    adapter = TelnyxMediaSocket(None, settings(), call, generation="1", token="t" * 32)
    sid = str(uuid.uuid4())
    start = {"event": "start", "stream_id": sid, "start": {"call_control_id": call.control_id,
             "media_format": {"encoding": "L16", "sample_rate": 16000, "channels": 1}}}
    normalized = adapter.normalize(start)
    assert normalized["start"]["mediaFormat"]["sampleRate"] == 16000
    payload = base64.b64encode(b"\x01\x7f\xfe\x81" * 160).decode()
    assert adapter.normalize({"event": "media", "stream_id": sid,
        "media": {"track": "inbound", "payload": payload}})["media"]["payload"] == payload
    with pytest.raises(ValueError):
        adapter.normalize({"event": "media", "stream_id": str(uuid.uuid4()), "media": {}})
    downgrade = TelnyxMediaSocket(None, settings(), call, generation="1", token="t" * 32)
    start["start"]["media_format"] = {"encoding": "PCMU", "sample_rate": 8000, "channels": 1}
    with pytest.raises(ValueError):
        downgrade.normalize(start)


@pytest.mark.parametrize("clock_scale", [1, 16])
def test_l16_media_clocks_keep_real_duration_nonzero_origin_and_packet_gaps(clock_scale):
    async def run():
        gateway = TelnyxLegs(settings())
        call = gateway.bind(identifiers())
        adapter = TelnyxMediaSocket(None, settings(), call, generation="1", token="t" * 32)
        stream_id = str(uuid.uuid4())
        adapter.normalize({"event": "start", "stream_id": stream_id, "start": {
            "call_control_id": call.control_id,
            "media_format": {"encoding": "L16", "sample_rate": 16000, "channels": 1}}})
        captured = []
        controller = SimpleNamespace(relay_ready=lambda _: False, elapsed_ms=lambda _: 7902,
            on_audio=lambda sid, role, frame, timestamp: captured.append((frame, timestamp)))
        router = CallRouter("session", controller, provider="telnyx")
        leg = SimpleNamespace(generation=1, counters={"frames_in": 0, "rejected": 0})
        frame = b"\x01\x7f\xfe\x81" * 160
        payload = base64.b64encode(frame).decode()
        # Both observed 320-tick L16 packets and millisecond timestamps work;
        # the missing third packet retains exactly 20 ms of recording silence.
        for chunk, relative_ms in ((1, 0), (2, 20), (4, 60)):
            event = adapter.normalize({"event": "media", "stream_id": stream_id,
                "media": {"track": "inbound", "chunk": str(chunk),
                    "timestamp": str(123456 + relative_ms * clock_scale), "payload": payload}})
            assert event["media"]["payload"] == payload
            assert int(event["media"]["timestamp"]) == relative_ms
            assert await router._dispatch(REMOTE, leg, event) == 0
        assert captured == [(frame, 7902), (frame, 7922), (frame, 7962)]
        assert leg.counters["frames_in"] == 3
    asyncio.run(run())


def test_unconfirmed_l16_clock_does_not_inflate_recording_and_wrap_is_supported():
    gateway = TelnyxLegs(settings())
    call = gateway.bind(identifiers())
    adapter = TelnyxMediaSocket(None, settings(), call, generation="1", token="t" * 32)
    stream_id = str(uuid.uuid4())
    adapter.normalize({"event": "start", "stream_id": stream_id, "start": {
        "call_control_id": call.control_id,
        "media_format": {"encoding": "L16", "sample_rate": 16000, "channels": 1}}})
    payload = base64.b64encode(bytes(640)).decode()
    def media(timestamp, chunk):
        return adapter.normalize({"event": "media", "stream_id": stream_id,
            "media": {"timestamp": timestamp, "chunk": chunk, "payload": payload}})["media"]
    assert media(0xFFFFFFFF - 1000, 1)["timestamp"] == "0"
    # No confirmed units yet: a strange initial delta follows audio duration.
    assert media(0xFFFFFFFF - 320, 2)["timestamp"] == "20"
    assert media(0xFFFFFFFF, 3)["timestamp"] == "40"
    assert media(319, 4)["timestamp"] == "60"
    for invalid in (True, -1, 1.5, "1e3", "-1", "9" * 100, 0x100000000):
        with pytest.raises(ValueError, match="counter"):
            media(invalid, 5)
    with pytest.raises(ValueError, match="clock jump"):
        media(1_000_000_000, 5)


def test_webhook_retry_metadata_does_not_repeat_effects_and_forgery_is_rejected():
    private = Ed25519PrivateKey.generate()
    configured = settings()
    configured.telnyx_public_key = base64.b64encode(private.public_key().public_bytes_raw()).decode()
    spawned = []
    class Store:
        def spawn(self, coro):
            spawned.append(1)
            coro.close()
    app = FastAPI()
    register_telnyx_routes(app, configured, Store(), None, TelnyxLegs(configured))
    event = {"data": {"id": "event-1", "event_type": "unknown", "payload": {}}, "meta": {"attempt": 1}}
    def signed(client, value, *, forge=False):
        body = json.dumps(value).encode()
        stamp = str(int(time.time()))
        signature = base64.b64encode(private.sign(stamp.encode() + b"|" + body)).decode()
        return client.post("/telnyx/events", content=body + (b" " if forge else b""),
            headers={"telnyx-timestamp": stamp, "telnyx-signature-ed25519": signature})
    with TestClient(app) as client:
        assert signed(client, event).status_code == 204
        event["meta"]["attempt"] = 2
        assert signed(client, event).status_code == 204
        assert len(spawned) == 1
        assert signed(client, event, forge=True).status_code == 403
        event["data"]["event_type"] = "different"
        assert signed(client, event).status_code == 400


def test_inbound_reserves_returned_session_and_answers_only_once():
    configured = settings()
    requests = []
    session = SimpleNamespace(id="inbound", provider="telnyx", active=True)
    class Store:
        def find(self, sid):
            return session if sid == session.id else None
        async def record_status(self, *args, **kwargs):
            return {"action": "accepted", "status": args[3]}
        async def record_telephone_audio(self, *args):
            return False  # This fixture supplies no negotiated-codec fields.
    class Controller:
        count = 0
        async def start_inbound(self, call_sid, caller, *, provider):
            self.count += 1
            assert provider == "telnyx"
            return session
        def inbound_twiml(self, value):
            return leg_twiml(configured.public_base_url, value.id, "remote", 1, "t" * 32)
    def api(request):
        requests.append(request.url.path)
        return httpx.Response(200, json={"data": {"result": "ok"}})
    async def run():
        gateway = TelnyxLegs(configured, transport=httpx.MockTransport(api))
        controller, store = Controller(), Store()
        payload = {**identifiers(), "direction": "incoming", "connection_id": configured.telnyx_connection_id,
                   "from": "+14155550100", "to": configured.telnyx_number}
        event = {"event_type": "call.initiated", "payload": payload}
        await handle_event(event, configured, store, controller, gateway)
        await handle_event(event, configured, store, controller, gateway)
        assert controller.count == 1
        assert len(requests) == 1 and requests[0].endswith("/answer")
        await handle_event({"event_type": "call.answered", "payload": payload},
                           configured, store, controller, gateway)
        assert requests[-1].endswith("/streaming_start")
    asyncio.run(run())


def test_native_voicemail_recording_is_private_durable_and_late_callback_finishes_receipt(tmp_path):
    configured = settings()
    configured.voicemail_storage_dir, configured.voicemail_max_seconds = str(tmp_path), 120
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16000)
        audio.writeframes(b"\x01\x00" * 16000)
    wav = buffer.getvalue()
    requests = []
    session = SimpleNamespace(id="inbound", active=False, provider="telnyx")
    class Store:
        def find(self, sid):
            return session if sid == session.id else None
    class Receipt:
        saved = None
        finished = None
        def recording(self, *args):
            self.saved = args
        def finish(self, call_sid):
            self.finished = call_sid
    class Controller:
        voicemails = Receipt()
        ended = None
        async def end(self, session_id, reason):
            self.ended = (session_id, reason)
    def api(request):
        requests.append(request)
        return httpx.Response(200, content=wav)
    async def run():
        gateway = TelnyxLegs(configured, transport=httpx.MockTransport(api))
        call = gateway.bind(identifiers(), parse_plan(
            leg_twiml(configured.public_base_url, session.id, "remote", 1, "t" * 32),
            configured.public_base_url))
        call.recording, call.status = True, "completed"  # Caller hung up before save event.
        controller = Controller()
        await handle_event({"event_type": "call.recording.saved", "payload": {
            "call_leg_id": call.leg_id, "connection_id": configured.telnyx_connection_id,
            "recording_urls": {"wav": "https://recordings.s3.amazonaws.com/private.wav?signature=secret"},
            "recording_started_at": "2026-10-01T00:00:00Z",
            "recording_ended_at": "2026-10-01T00:00:01Z"}},
            configured, Store(), controller, gateway)
        recording_sid = virtual_sid(call.leg_id, "RE")
        assert controller.voicemails.saved == (call.sid, recording_sid, "completed", 1)
        assert controller.ended == (session.id, "voicemail-recording-completed")
        assert gateway.has_recording(recording_sid)
        assert await gateway.recording_audio(recording_sid) == wav
        assert "authorization" not in requests[0].headers
        assert recording_path(configured, recording_sid).stat().st_mode & 0o777 == 0o600
        restarted = TelnyxLegs(configured)
        assert restarted.has_recording(recording_sid)
        assert await restarted.recording_audio(recording_sid) == wav
    asyncio.run(run())


def test_voicemail_record_command_is_bounded_and_not_auto_hung_up():
    configured = settings()
    plan = parse_plan('<Response><Record maxLength="120" playBeep="true" finishOnKey="#"/>'
                      '<Hangup/></Response>', configured.public_base_url)
    requests = []
    def api(request):
        requests.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"data": {"result": "ok"}})
    async def run():
        gateway = TelnyxLegs(configured, transport=httpx.MockTransport(api))
        call = gateway.bind(identifiers(), plan)
        call.status = "in-progress"
        await gateway.advance(call)
        assert len(requests) == 1 and requests[0][0].endswith("/record_start")
        body = requests[0][1]
        assert body["recording_track"] == "inbound" and body["max_length"] == 120
        assert body["play_beep"] is True and body["transcription"] is False
        assert call.waiting == "call.recording.saved" and call.recording
    asyncio.run(run())


def test_recording_rejects_external_host_and_redirect(tmp_path):
    configured = settings()
    configured.voicemail_storage_dir, configured.voicemail_max_seconds = str(tmp_path), 120
    gateway = TelnyxLegs(configured)
    call = gateway.bind(identifiers())
    requests = []
    def api(request):
        requests.append(request)
        return httpx.Response(302, headers={"Location": "https://attacker.example/audio.wav"})
    async def run():
        with pytest.raises(ValueError):
            await preserve_recording(configured, call, {"recording_urls": {"wav": "https://127.0.0.1/audio.wav"}},
                                     transport=httpx.MockTransport(api))
        assert not requests
        with pytest.raises(httpx.HTTPStatusError):
            await preserve_recording(configured, call,
                {"recording_urls": {"wav": "https://recordings.s3.amazonaws.com/audio.wav"}},
                transport=httpx.MockTransport(api))
        assert len(requests) == 1
    asyncio.run(run())


def test_old_prompt_completion_cannot_advance_replacement_prompt():
    configured = settings()
    session = SimpleNamespace(id="s", active=True, provider="telnyx")
    class Store:
        def find(self, sid):
            return session if sid == session.id else None
    requests = []
    def api(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"data": {"result": "ok"}})
    async def run():
        gateway = TelnyxLegs(configured, transport=httpx.MockTransport(api))
        ids = identifiers()
        call = gateway.bind(ids, parse_plan(leg_twiml(configured.public_base_url,
            "s", "owner", 1, "t" * 32, prompt="Old prompt."), configured.public_base_url))
        call.status = "in-progress"
        await gateway.advance(call)
        old_state = requests[-1]["client_state"]
        await gateway.replace_twiml(call.sid, leg_twiml(configured.public_base_url,
            "s", "owner", 1, "t" * 32, prompt="Replacement prompt."))
        current_state = requests[-1]["client_state"]
        event = {"event_type": "call.speak.ended", "payload": {**ids, "client_state": old_state}}
        await handle_event(event, configured, Store(), None, gateway)
        assert call.waiting == "call.speak.ended" and len(requests) == 2
        event["payload"]["client_state"] = current_state
        await handle_event(event, configured, Store(), None, gateway)
        assert call.waiting == "" and len(requests) == 3
    asyncio.run(run())
