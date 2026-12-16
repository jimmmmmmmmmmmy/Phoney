"""Provider selection is immutable, authorized, and keeps HD browser audio."""

import asyncio
import base64
import struct
from dataclasses import replace
import uuid

import pytest

from fastapi.testclient import TestClient
from app import create_app
from operator_service.sessions import OperatorRejected, OperatorSessions
from support.operator_routes import SETTINGS, HEADERS, DESTINATION, Dialer, until


def hd_settings(**kwargs):
    return replace(SETTINGS, telnyx_enabled=True, telnyx_api_key="test-key",
                   telnyx_number="+15555550123", telnyx_connection_id="123456789",
                   telnyx_public_key=base64.b64encode(bytes(32)).decode(), **kwargs)


def test_provider_selection_is_part_of_idempotency_and_service_numbers_cannot_be_dialed():
    async def check():
        store = OperatorSessions(hd_settings())
        key = str(uuid.uuid4())
        try:
            first, reused = await store.reserve_outbound(DESTINATION, "", key,
                                                        provider="telnyx", browser_requested=True)
            assert first.provider == "telnyx" and first.browser_audio and not reused
            retry, reused = await store.reserve_outbound(DESTINATION, "", key,
                                                        provider="telnyx", browser_requested=True)
            assert retry is first and reused
            with pytest.raises(OperatorRejected, match="idempotency-conflict"):
                await store.reserve_outbound(DESTINATION, "", key, provider="twilio")
            assert not store.destination_allowed(store.settings.telnyx_number)
            assert not store.destination_allowed(store.settings.twilio_number)
        finally:
            await store.close()
    asyncio.run(check())


def test_telnyx_browser_token_selects_wideband_and_bypasses_twilio_native_conference():
    settings = hd_settings(browser_voice_enabled=True, api_key="SK" + "1" * 32,
                           api_secret="test-secret", twilio_browser_app_sid="AP" + "2" * 32,
                           twilio_conference_app_sid="AP" + "3" * 32)
    with TestClient(create_app(settings, operator_dialer=Dialer())) as client:
        config = client.get("/api/calls/config", headers=HEADERS).json()
        assert {p["id"] for p in config["providers"]} == {"twilio", "telnyx"}
        response = client.post("/api/calls/outbound", headers={**HEADERS, "Idempotency-Key": str(uuid.uuid4())},
                               json={"to": DESTINATION, "provider": "telnyx", "browser_audio": True})
        assert response.status_code == 202
        sid = response.json()["session_id"]
        session = client.app.state.operator.find(sid)
        assert session.provider == "telnyx" and not session.native_conference
        assert client.app.state.operator_controller.router(sid).audio_format.sample_rate == 16000
        grant = client.post(f"/api/sessions/{sid}/browser-token", headers=HEADERS)
        assert grant.status_code == 200
        assert grant.json()["audio_format"] == "pcm_s16le"
        assert grant.json()["sample_rate"] == 16000 and grant.json()["frame_bytes"] == 640
        # The diagnostic observer receives aligned 8 kHz samples while live
        # Telnyx audio remains native 16 kHz, even across odd HTTP chunks.
        controller = client.app.state.operator_controller
        observed = []
        controller.source_callback = lambda session, phase, chunk, stamp: observed.append(chunk)
        raw = struct.pack("<hhhh", 1000, 3000, -1000, -3000)
        controller.source_audio(sid, "reply", raw[:3])
        assert observed == []
        controller.source_audio(sid, "reply", raw[3:])
        from voice_stack.audio import pcm16_to_ulaw
        assert observed == [pcm16_to_ulaw(struct.pack("<hh", 2000, -2000))]
        assert controller.router(sid).audio_format.sample_rate == 16000


def test_disabled_or_unknown_provider_cannot_place_calls():
    with TestClient(create_app(SETTINGS, operator_dialer=Dialer())) as client:
        for provider, expected in (("telnyx", 409), ("invalid", 400)):
            response = client.post("/api/calls/outbound",
                headers={**HEADERS, "Idempotency-Key": str(uuid.uuid4())},
                json={"to": DESTINATION, "provider": provider})
            assert response.status_code == expected


def test_slow_recording_cleanup_does_not_delay_surviving_phone_hangup():
    dialer = Dialer()
    with TestClient(create_app(SETTINGS, operator_dialer=dialer)) as client:
        controller = client.app.state.operator_controller
        release = client.portal.call(asyncio.Event)
        async def slow_observer(session):
            await release.wait()
        controller.call_end_callback = slow_observer
        response = client.post("/api/calls/outbound",
            headers={**HEADERS, "Idempotency-Key": str(uuid.uuid4())}, json={"to": DESTINATION})
        assert response.status_code == 202
        until(client, lambda: bool(dialer.created))
        sid = response.json()["session_id"]
        ending = client.portal.start_task_soon(controller.end, sid, "test-end")
        try:
            until(client, lambda: bool(dialer.ended))
            assert not ending.done()
        finally:
            client.portal.call(release.set)
        ending.result(timeout=2)
