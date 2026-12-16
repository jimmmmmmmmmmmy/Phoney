"""Exercise signed Telnyx lifecycle and both native PCM websocket legs."""

import asyncio
import base64
import json
import time
import uuid
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from urllib.parse import urlsplit

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app import create_app
from operator_service.sessions import CONNECTED, ENDED, OWNER, REMOTE, OperatorRejected
from support.media_webhooks import Gateway
from support.operator_routes import DESTINATION, HEADERS, SETTINGS, await_frame, next_event, settle, until
from test_telnyx_hd_audio import pcm_tone


@contextmanager
def telnyx_client(*, inbound=False):
    signer = Ed25519PrivateKey.generate()
    public_key = signer.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    settings = replace(SETTINGS, telnyx_enabled=True, telnyx_api_key="offline-key",
        telnyx_number="+15555550123", telnyx_connection_id="1234567890",
        telnyx_public_key=base64.b64encode(public_key).decode())
    if inbound:
        # Isolate carrier call flow from the production inbound AI/STT setup.
        settings = SimpleNamespace(**vars(settings), switchboard_ready=settings.switchboard_ready,
                                   operator_ready=settings.operator_ready)
        settings.operator_inbound_enabled = True
    requests = []
    def respond(request):
        payload = json.loads(request.content) if request.content else None
        requests.append((request.method, request.url.path, payload))
        if request.method == "POST" and request.url.path == "/v2/calls":
            leg_id = str(uuid.uuid4())
            return httpx.Response(200, json={"data": {"call_leg_id": leg_id,
                "call_control_id": "control-" + leg_id}})
        if request.method == "GET":
            return httpx.Response(200, json={"data": {"is_alive": True}})
        return httpx.Response(200, json={"data": {}})
    with TestClient(create_app(settings, gateway=Gateway()), base_url=settings.public_base_url) as client:
        client.app.state.telnyx_gateway.transport = httpx.MockTransport(respond)
        yield client, settings, signer, requests


def signed_event(client, signer, call, kind, **fields):
    event_id = str(uuid.uuid4())
    payload = {"call_control_id": call.control_id, "call_leg_id": call.leg_id,
               "connection_id": client.app.state.operator.settings.telnyx_connection_id, **fields}
    raw = json.dumps({"data": {"id": event_id, "event_type": kind, "payload": payload}},
                     separators=(",", ":")).encode()
    stamp = str(int(time.time()))
    headers = {"content-type": "application/json", "telnyx-timestamp": stamp,
        "telnyx-signature-ed25519": base64.b64encode(signer.sign(stamp.encode() + b"|" + raw)).decode()}
    return client.post("/telnyx/events", content=raw, headers=headers)


def reserve_browser(client):
    response = client.post("/api/calls/outbound", headers={**HEADERS, "Idempotency-Key": str(uuid.uuid4())},
                           json={"provider": "telnyx", "browser_audio": True, "to": DESTINATION})
    assert response.status_code == 202, response.text
    sid = response.json()["session_id"]
    assert response.json()["provider"] == "telnyx"
    grant = client.post(f"/api/sessions/{sid}/browser-token", headers=HEADERS)
    assert grant.status_code == 200, grant.text
    assert grant.json()["audio_format"] == "pcm_s16le"
    assert grant.json()["sample_rate"] == 16000 and grant.json()["frame_bytes"] == 640
    return sid, grant.json()


def media_url(call):
    parts = urlsplit(call.plan.stream_url)
    return parts.path + "?" + parts.query


def media_start(call, stream_id):
    return {"event": "start", "stream_id": stream_id, "sequence_number": "1", "start": {
        "call_control_id": call.control_id,
        "media_format": {"encoding": "L16", "sample_rate": 16000, "channels": 1}}}


def await_event(client, socket, kind):
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        value = next_event(client, socket, timeout=.25)
        if value and value.get("event") == kind:
            return value
    raise AssertionError(f"Expected {kind} event")


def test_browser_and_telnyx_exchange_hd_pcm_and_confirm_only_uncleared_marks():
    with telnyx_client() as (client, settings, signer, requests):
        sid, grant = reserve_browser(client)
        store, controller = client.app.state.operator, client.app.state.operator_controller
        with client.websocket_connect(grant["url"], headers={"Origin": settings.public_base_url}) as browser:
            browser.send_json({"event": "start", "token": grant["token"]})
            assert next_event(client, browser)["event"] == "ready"
            until(client, lambda: bool(client.app.state.telnyx_gateway.calls))
            call = next(iter(client.app.state.telnyx_gateway.calls.values()))
            assert len([r for r in requests if r[1] == "/v2/calls"]) == 1
            assert signed_event(client, signer, call, "call.answered").status_code == 204
            until(client, lambda: call.stream_active)
            command = next(r[2] for r in requests if r[1].endswith("/actions/streaming_start"))
            assert command["stream_codec"] == command["stream_bidirectional_codec"] == "L16"
            assert command["stream_bidirectional_sampling_rate"] == 16000
            stream_id = str(uuid.uuid4())
            with client.websocket_connect(media_url(call)) as remote:
                remote.send_json(media_start(call, stream_id))
                until(client, lambda: store.find(sid).phase == CONNECTED)
                owner_frame, remote_frame = pcm_tone(5000), pcm_tone(6000)
                browser.send_json({"event": "media", "media": {"track": "inbound", "timestamp": "0",
                    "payload": base64.b64encode(owner_frame).decode()}})
                assert "streamSid" not in await_frame(client, remote, owner_frame)
                remote.send_json({"event": "media", "stream_id": stream_id, "sequence_number": "2",
                    "media": {"track": "inbound", "timestamp": "0", "payload": base64.b64encode(remote_frame).decode()}})
                await_frame(client, browser, remote_frame)
                assert controller.router(sid).audio_format.sample_rate == 16000
                browser.send_json({"event": "dtmf", "sequenceNumber": "10", "dtmf": {"digit": "3"}})
                browser.send_json({"event": "dtmf", "sequenceNumber": "11", "dtmf": {"digit": "3"}})
                until(client, lambda: any(r[1].endswith("/actions/send_dtmf") for r in requests))
                digits = [r[2]["digits"] for r in requests if r[1].endswith("/actions/send_dtmf")]
                assert digits == ["33"], "Repeated browser digits must reach the remote IVR once each"
                future = client.portal.start_task_soon(controller.wait_for_mark, sid, "native-playback")
                mark = await_event(client, remote, "mark")
                assert mark["mark"]["name"] == "native-playback"
                assert not future.done(), "A sent mark must wait for provider playback confirmation"
                remote.send_json({"event": "mark", "stream_id": stream_id, "sequence_number": "3", "mark": mark["mark"]})
                assert future.result(timeout=2)
                assert store.mark_state(sid, REMOTE, "native-playback") == "played"
                future = client.portal.start_task_soon(controller.wait_for_mark, sid, "interrupted")
                mark = await_event(client, remote, "mark")
                def clear():
                    controller._note_cleared(sid, controller.router(sid).clear(REMOTE))
                    controller._note_interrupted(sid)
                client.portal.call(clear)
                await_event(client, remote, "clear")
                remote.send_json({"event": "mark", "stream_id": stream_id, "sequence_number": "4", "mark": mark["mark"]})
                with pytest.raises(OperatorRejected, match="playback-interrupted"):
                    future.result(timeout=2)
                assert store.mark_state(sid, REMOTE, "interrupted") == "played-after-clear"
                assert signed_event(client, signer, call, "call.hangup", hangup_cause="normal_clearing", call_duration=42).status_code == 204
                until(client, lambda: store.find(sid).phase == ENDED)
                assert store.find(sid).duration_seconds == 42


def test_telnyx_socket_tokens_stream_identity_and_codec_downgrades_are_rejected():
    with telnyx_client() as (client, settings, signer, requests):
        sid, grant = reserve_browser(client)
        store = client.app.state.operator
        with client.websocket_connect(grant["url"], headers={"Origin": settings.public_base_url}) as browser:
            browser.send_json({"event": "start", "token": grant["token"]})
            assert next_event(client, browser)["event"] == "ready"
            until(client, lambda: bool(client.app.state.telnyx_gateway.calls))
            call = next(iter(client.app.state.telnyx_gateway.calls.values()))
            assert signed_event(client, signer, call, "call.answered").status_code == 204
            until(client, lambda: call.stream_active)
            for invalid in [media_url(call).replace(call.plan.token, "wrong-token"),
                            media_url(call).replace("generation=1", "generation=99")]:
                with pytest.raises(WebSocketDisconnect):
                    with client.websocket_connect(invalid):
                        pass
            stream_id = str(uuid.uuid4())
            with client.websocket_connect(media_url(call)) as remote:
                wrong = media_start(call, stream_id)
                wrong["start"]["media_format"]["sample_rate"] = 8000
                remote.send_json(wrong)
                settle(client)
                assert not store.find(sid).legs[REMOTE].attached
                remote.send_json(media_start(call, stream_id))
                until(client, lambda: store.find(sid).phase == CONNECTED)
                with pytest.raises(WebSocketDisconnect):
                    with client.websocket_connect(media_url(call)):
                        pass
                frame = pcm_tone()
                remote.send_json({"event": "media", "stream_id": "wrong-stream", "media": {
                    "payload": base64.b64encode(frame).decode()}})
                settle(client)
                assert store.find(sid).legs[REMOTE].counters["frames_in"] == 0
                remote.send_json({"event": "media", "stream_id": stream_id, "media": {
                    "payload": base64.b64encode(frame).decode()}})
                await_frame(client, browser, frame)
                assert store.find(sid).legs[REMOTE].counters["frames_in"] == 1


def test_signed_inbound_call_answers_and_relays_hd_to_the_phone_owner():
    with telnyx_client(inbound=True) as (client, settings, signer, requests):
        gateway, store = client.app.state.telnyx_gateway, client.app.state.operator
        incoming = SimpleNamespace(control_id="incoming-control", leg_id=str(uuid.uuid4()))
        assert signed_event(client, signer, incoming, "call.initiated", direction="incoming",
            to=settings.telnyx_number, **{"from": DESTINATION}).status_code == 204
        until(client, lambda: bool(store.sessions))
        session = next(iter(store.sessions.values()))
        assert session.provider == "telnyx" and session.direction == "inbound"
        until(client, lambda: len(gateway.calls) == 2)
        remote_call = next(call for call in gateway.calls.values() if call.control_id == incoming.control_id)
        owner_call = next(call for call in gateway.calls.values() if call is not remote_call)
        assert signed_event(client, signer, remote_call, "call.answered").status_code == 204
        until(client, lambda: remote_call.waiting == "call.speak.ended")
        assert signed_event(client, signer, remote_call, "call.speak.ended").status_code == 204
        assert signed_event(client, signer, owner_call, "call.answered").status_code == 204
        until(client, lambda: remote_call.stream_active and owner_call.stream_active)
        remote_stream, owner_stream = str(uuid.uuid4()), str(uuid.uuid4())
        with client.websocket_connect(media_url(remote_call)) as remote:
            remote.send_json(media_start(remote_call, remote_stream))
            with client.websocket_connect(media_url(owner_call)) as owner:
                owner.send_json(media_start(owner_call, owner_stream))
                until(client, lambda: session.phase == CONNECTED)
                frame = pcm_tone(5000)
                owner.send_json({"event": "media", "stream_id": owner_stream,
                    "media": {"track": "inbound", "payload": base64.b64encode(frame).decode()}})
                await_frame(client, remote, frame)
                remote.send_json({"event": "media", "stream_id": remote_stream,
                    "media": {"track": "inbound", "payload": base64.b64encode(frame).decode()}})
                await_frame(client, owner, frame)
                assert signed_event(client, signer, remote_call, "call.hangup", hangup_cause="normal_clearing").status_code == 204
                until(client, lambda: session.phase == ENDED)
                until(client, lambda: any(r[1].endswith("/actions/hangup") for r in requests))
