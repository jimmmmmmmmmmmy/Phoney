"""Focused product and boundary checks for Twilio-native live transcription."""

import json
from xml.etree import ElementTree

from support.live_transcription_routes import final_session, live_client, wait_for
from support.media_webhooks import (
    PARENT,
    assert_socket_closed,
    read_manifest,
    send_audio,
    send_start,
    signed_post,
    socket_headers,
    stop_message,
    stream_and_token,
)

TRANSCRIPTION_SID = "GT" + "c" * 32


def _transcription_post(client, settings, payload):
    return signed_post(
        client,
        settings,
        f"/transcription/events/{PARENT}",
        {"AccountSid": settings.account_sid, "CallSid": PARENT, "TranscriptionSid": TRANSCRIPTION_SID, **payload},
    )


def test_signed_twilio_realtime_transcription_reaches_dashboard_and_exports(tmp_path):
    with live_client(tmp_path) as (client, settings, gateway):
        voice_resp = signed_post(
            client,
            settings,
            "/voice",
            {"AccountSid": settings.account_sid, "CallSid": PARENT,
             "From": "+15555550300", "To": settings.twilio_number, "Direction": "inbound"},
        )
        assert voice_resp.status_code == 200
        root = ElementTree.fromstring(voice_resp.text)
        stream_tag = root.find("./Start/Stream")
        assert stream_tag is not None
        token = stream_tag.find("./Parameter[@name='token']").attrib["value"]
        transcription_tag = root.find("./Start/Transcription")
        assert transcription_tag is not None
        assert transcription_tag.attrib["statusCallbackUrl"] == f"{settings.public_base_url}/transcription/events/{PARENT}"
        assert transcription_tag.attrib["track"] == "both_tracks"
        assert transcription_tag.attrib["transcriptionEngine"] == "google"

        assert client.get("/api/transcripts").status_code == 200
        with client.websocket_connect(f"/media/{PARENT}/", headers=socket_headers(settings)) as socket:
            send_start(socket, settings, token)
            send_audio(socket, track="inbound", sample=0x00)
            send_audio(socket, track="outbound", sample=0x80)

            assert _transcription_post(client, settings, {"TranscriptionEvent": "transcription-started"}).status_code == 204
            assert _transcription_post(client, settings, {
                "TranscriptionEvent": "transcription-content",
                "Track": "inbound_track",
                "Final": "false",
                "SequenceId": "1",
                "TranscriptionData": json.dumps({"transcript": "Still speaking", "confidence": 0.9}),
            }).status_code == 204
            live = client.get("/api/transcripts").json()
            assert live["provider"] == "twilio"
            assert live["selected_call_sid"] == PARENT
            assert live["sessions"][0]["tracks"]["inbound"]["interim"] == "Still speaking"

            assert _transcription_post(client, settings, {
                "TranscriptionEvent": "transcription-content",
                "Track": "inbound_track",
                "Final": "true",
                "SequenceId": "2",
                "TranscriptionData": json.dumps({"transcript": "Caller words.", "confidence": 0.95}),
            }).status_code == 204
            assert _transcription_post(client, settings, {
                "TranscriptionEvent": "transcription-content",
                "Track": "outbound_track",
                "Final": "true",
                "SequenceId": "3",
                "TranscriptionData": json.dumps({"transcript": "Playback words.", "confidence": 0.92}),
            }).status_code == 204
            assert _transcription_post(client, settings, {"TranscriptionEvent": "transcription-stopped"}).status_code == 204

            socket.send_json(stop_message(settings))
            assert assert_socket_closed(socket) == 1000

        wait_for(client, lambda: client.app.state.transcription.active_count == 0
                 and client.app.state.media_capture.active_count == 0)
        exported = client.get(f"/api/transcripts/{PARENT}/export?format=json")
        assert exported.status_code == 200
        assert exported.json()["provider"] == "twilio"
        session = exported.json()["session"]
        assert session["status"] == "completed" and session["ended_at"]
        assert {(item["track"], item["text"]) for item in session["segments"]} == {
            ("inbound", "Caller words."),
            ("outbound", "Playback words."),
        }
        assert session["tracks"]["inbound"]["interim"] == ""
        assert session["tracks"]["outbound"]["meaning"] == "caller-playback"
        plain = client.get(f"/api/transcripts/{PARENT}/export?format=txt")
        assert "Caller input: Caller words." in plain.text
        assert "Caller playback: Playback words." in plain.text
        saved = json.loads((tmp_path / "transcripts" / f"{PARENT}.json").read_text())
        assert saved["segments"] == session["segments"]
        assert all(track["frames"] == 1 for track in read_manifest(settings)["tracks"].values())
        assert client.app.state.switchboard.active_count == 1
        assert gateway.ended_calls == []
