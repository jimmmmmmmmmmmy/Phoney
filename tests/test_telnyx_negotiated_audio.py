"""Telephone HD evidence comes from signed answer events, never a PCM stream."""

import json
import uuid

import pytest

from operator_service.sessions import CONNECTED, telephone_audio
from support.dashboard_dialer_ui import run_dialer
from support.operator_routes import HEADERS, next_event, until
from test_telnyx_transport_integration import (
    media_start, media_url, reserve_browser, signed_event, telnyx_client,
)


@pytest.mark.parametrize("codec,rate,quality,audio_rate", [
    ("PCMU", 8000, "standard", 8000),
    ("G711A", "8000", "standard", 8000),
    ("G722", 8000, "hd", 16000),
    ("G.722", 16000, "hd", 16000),
    ("AMR-WB", 16000, "hd", 16000),
    ("opus", 48000, "hd", 48000),
    ("OPUS", 8000, "standard", 8000),
    ("L16", 16000, "hd", 16000),
])
def test_codec_classification_respects_g722_audio_bandwidth(codec, rate, quality, audio_rate):
    observation = telephone_audio(codec, rate)
    assert observation["quality"] == quality
    assert observation["audio_sample_rate"] == audio_rate


@pytest.mark.parametrize("codec,rate", [
    (None, 16000), ("private-token", 16000), ("OPUS" * 100, 16000),
    ("OPUS", None), ("OPUS", True), ("OPUS", 16000.0),
    ("OPUS", -8000), ("OPUS", "1e4"), ("OPUS", "9" * 100),
    ("OPUS", 99999),
])
def test_unknown_or_malformed_observations_cannot_claim_hd(codec, rate):
    assert telephone_audio(codec, rate) is None


def test_signed_narrowband_answer_is_status_visible_and_persisted_after_stream_start(tmp_path):
    with telnyx_client() as (client, settings, signer, requests):
        sid, grant = reserve_browser(client)
        store = client.app.state.operator
        quality = client.app.state.call_quality
        quality.path = tmp_path / "audio-quality"
        with client.websocket_connect(grant["url"], headers={"Origin": settings.public_base_url}) as browser:
            browser.send_json({"event": "start", "token": grant["token"]})
            assert next_event(client, browser)["event"] == "ready"
            until(client, lambda: bool(client.app.state.telnyx_gateway.calls))
            call = next(iter(client.app.state.telnyx_gateway.calls.values()))
            unsigned = {"data": {"id": str(uuid.uuid4()), "event_type": "call.answered",
                "payload": {"call_control_id": call.control_id, "call_leg_id": call.leg_id,
                    "codec": "OPUS", "sampling_rate": 48000}}}
            assert client.post("/telnyx/events", json=unsigned).status_code == 403
            assert store.find(sid).legs["remote"].telephone_audio is None
            assert signed_event(client, signer, call, "call.answered", codec="PCMU", sampling_rate=8000,
                stream_auth_token="never-persist-this-token").status_code == 204
            until(client, lambda: store.find(sid).legs["remote"].telephone_audio is not None)
            status = client.get(f"/api/sessions/{sid}", headers=HEADERS).json()
            assert status["sample_rate"] == 16000  # The independent app stream.
            assert status["legs"]["remote"]["telephone_audio"] == {
                "codec": "PCMU", "sampling_rate": 8000, "audio_sample_rate": 8000,
                "quality": "standard"}
            assert status["legs"]["owner"]["telephone_audio"] is None
            assert quality.snapshot_live(call.sid) is None, "Answer precedes diagnostics startup"
            with client.websocket_connect(media_url(call)) as remote:
                remote.send_json(media_start(call, str(uuid.uuid4())))
                until(client, lambda: store.find(sid).phase == CONNECTED)
                events = quality.snapshot_live(call.sid)["events"]
                observed = [event for event in events if event["event"] == "telephone-audio-negotiated"]
                assert len(observed) == 1
                assert observed[0]["role"] == "remote" and observed[0]["quality"] == "standard"
                assert observed[0]["codec"] == "PCMU" and observed[0]["sampling_rate"] == 8000
                assert "never-persist-this-token" not in json.dumps(events)
                assert signed_event(client, signer, call, "call.answered",
                    codec="PCMU", sampling_rate=8000).status_code == 204
                assert signed_event(client, signer, call, "call.answered",
                    codec="untrusted-private-text", sampling_rate=48000).status_code == 204
                client.portal.call(store.wait_idle)
                assert len([event for event in quality.snapshot_live(call.sid)["events"]
                    if event["event"] == "telephone-audio-negotiated"]) == 1
                assert client.post(f"/api/sessions/{sid}/end", headers=HEADERS).status_code == 200
                until(client, lambda: quality.snapshot(call.sid) is not None)
                persisted = quality.snapshot(call.sid)
                assert any(event.get("codec") == "PCMU" for event in persisted["events"])
                assert "never-persist-this-token" not in json.dumps(persisted)


def test_dialer_quality_follows_remote_telephone_evidence_not_16k_app_stream():
    run_dialer(r"""
assert.equal($('dialer-audio-quality').hidden,true,'Unknown negotiation must not claim HD');
currentConfig.active_session.legs.remote.telephone_audio={codec:'PCMU',sampling_rate:8000,quality:'standard'};
window.dispatch('focus');await settle();
assert.equal($('dialer-audio-quality').hidden,false);
assert.equal(text($('dialer-audio-quality')),'Phone audio: Standard');
currentConfig.active_session.legs.remote.telephone_audio={codec:'G722',sampling_rate:8000,quality:'hd'};
window.dispatch('focus');await settle();
assert.equal(text($('dialer-audio-quality')),'Phone audio: HD','G722 has a narrow RTP clock and wideband audio');
currentConfig.active_session.legs.remote.telephone_audio=null;
window.dispatch('focus');await settle();
assert.equal($('dialer-audio-quality').hidden,true);
assert.equal(text($('dialer-audio-quality')),'');
""", before="""
currentConfig.providers=[{id:'telnyx',label:'Telnyx'},{id:'twilio',label:'Twilio'}];
currentConfig.default_provider='telnyx';
currentConfig.active_session={id:sid,phase:'connected',provider:'telnyx',sample_rate:16000,
    legs:{remote:{telephone_audio:null}}};
""")
