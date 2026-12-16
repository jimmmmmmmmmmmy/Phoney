"""Twilio-only end-to-end TwiML, transcription, voicemail, and zero-key startup tests."""

import json
from xml.etree import ElementTree

from fastapi.testclient import TestClient

from app import create_app
from config import Settings
from support.media_webhooks import PARENT, signed_post

TRANSCRIPTION_SID = "GT" + "1" * 32
VM_TRANSCRIPTION_SID = "TR" + "2" * 32
RECORDING_SID = "RE" + "3" * 32
CALLEE_SID = "CA" + "9" * 32
CONF_SID = "CF" + "8" * 32


class SwitchboardGateway:
    def __init__(self):
        self.created = []
        self.redirected = []
        self.ended_calls = []
        self.ended_conferences = []

    async def create_participant(self, conference_sid, parent_sid, **kwargs):
        self.created.append((conference_sid, parent_sid))
        return CALLEE_SID

    async def redirect_call(self, call_sid, url):
        self.redirected.append((call_sid, url))

    async def end_call(self, sid):
        self.ended_calls.append(sid)

    async def end_conference(self, sid):
        self.ended_conferences.append(sid)


class FakeVoicemailDialer:
    def __init__(self, wav_bytes: bytes):
        self.wav_bytes = wav_bytes
        self.requested = []

    async def recording_audio(self, recording_sid: str) -> bytes:
        self.requested.append(recording_sid)
        return self.wav_bytes


def test_app_starts_and_serves_health_and_dashboard_with_only_dummy_twilio_env(monkeypatch):
    for key in list(monkeypatch._setitem) if hasattr(monkeypatch, "_setitem") else []:
        pass
    # Clear any ambient variables and provide ONLY minimal dummy Twilio credentials.
    for name in (
        "PUBLIC_BASE_URL", "CALLEE_NUMBER", "OWNER_NUMBER", "DATABASE_URL",
        "WORKSPACE_STORAGE_DIR", "MEDIA_CAPTURE_ENABLED", "TRANSCRIPTION_ENABLED",
        "VOICEMAIL_ENABLED", "LLM_ENABLED", "LLM_API_KEY", "TWILIO_API_KEY",
        "TWILIO_API_SECRET", "TWILIO_SAY_VOICE", "GREETING_NAME",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "AC" + "0" * 32)
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "dummy-local-auth-token")
    monkeypatch.setenv("TWILIO_NUMBER", "+15550100100")

    settings = Settings.from_env()
    assert settings.telephony_provider == "twilio"
    assert settings.public_base_url == "http://127.0.0.1:8000"
    assert settings.llm_enabled is False

    app = create_app(settings)
    with TestClient(app) as client:
        health = client.get("/health")
        assert health.status_code == 200
        body = health.json()
        assert body["status"] == "ok"
        assert body["telephony_provider"] == "twilio"
        assert body["speech_provider"] == "twilio"
        assert body["llm_enabled"] is False
        assert "telnyx_enabled" not in body
        assert "detection_enabled" not in body
        assert client.get("/dashboard").status_code == 200


def test_unconfigured_inbound_answer_uses_configured_twilio_say_voice():
    settings = Settings(
        account_sid="AC" + "1" * 32,
        auth_token="test-auth-token",
        public_base_url="https://operator.example",
        twilio_number="+15550100100",
        twilio_say_voice="Google.en-US-Neural2-F",
        twilio_say_language="en-US",
        greeting_name="Course Demo Line",
    )
    app = create_app(settings)
    with TestClient(app, base_url=settings.public_base_url) as client:
        response = signed_post(
            client,
            settings,
            "/voice",
            {"AccountSid": settings.account_sid, "CallSid": PARENT,
             "From": "+15550100200", "To": settings.twilio_number},
        )
        assert response.status_code == 200
        root = ElementTree.fromstring(response.text)
        say = root.find("./Say")
        assert say is not None
        assert say.text == "Course Demo Line"
        assert say.attrib["voice"] == "Google.en-US-Neural2-F"
        assert say.attrib["language"] == "en-US"
        assert root.find("./Hangup") is not None


def test_bridge_and_voicemail_twiml_with_twilio_native_transcription_and_audio(tmp_path):
    settings = Settings(
        account_sid="AC" + "1" * 32,
        auth_token="test-auth-token",
        public_base_url="https://operator.example",
        twilio_number="+15550100100",
        callee_number="+15550100199",
        twilio_say_voice="Polly.Matthew-Neural",
        twilio_say_language="en-US",
        twilio_transcription_engine="google",
        twilio_transcription_language="en-US",
        greeting_name="Lab Phone",
        transcription_enabled=True,
        transcript_storage_dir=str(tmp_path / "transcripts"),
        voicemail_enabled=True,
        voicemail_storage_dir=str(tmp_path / "voicemails"),
        call_details_storage_dir=str(tmp_path / "details"),
    )
    gateway = SwitchboardGateway()
    fake_wav = b"RIFF" + b"\x24\x00\x00\x00" + b"WAVE" + b"\x00" * 36
    dialer = FakeVoicemailDialer(fake_wav)
    app = create_app(settings, gateway=gateway, operator_dialer=dialer)

    with TestClient(app, base_url=settings.public_base_url) as client:
        # 1. Inbound /voice emits <Say>, <Start><Transcription> (without media capture), and <Dial><Conference>.
        voice_resp = signed_post(
            client,
            settings,
            "/voice",
            {"AccountSid": settings.account_sid, "CallSid": PARENT,
             "From": "+15550100200", "To": settings.twilio_number},
        )
        assert voice_resp.status_code == 200
        root = ElementTree.fromstring(voice_resp.text)
        says = root.findall("./Say")
        assert says[0].text == "Lab Phone"
        assert says[0].attrib["voice"] == "Polly.Matthew-Neural"
        assert root.find("./Start/Stream") is None
        tx = root.find("./Start/Transcription")
        assert tx is not None
        assert tx.attrib["statusCallbackUrl"] == f"{settings.public_base_url}/transcription/events/{PARENT}"
        assert tx.attrib["transcriptionEngine"] == "google"
        assert root.find("./Dial/Conference") is not None

        # Unsigned transcription callback is rejected.
        unsigned = client.post(
            f"/transcription/events/{PARENT}",
            data={"AccountSid": settings.account_sid, "CallSid": PARENT, "TranscriptionEvent": "transcription-started"},
        )
        assert unsigned.status_code == 403

        # 2. Simulate caller joining conference and callee failing to answer -> redirect to /voicemail/{call_sid}.
        assert signed_post(
            client,
            settings,
            f"/conference/events/{PARENT}",
            {
                "AccountSid": settings.account_sid,
                "ConferenceSid": CONF_SID,
                "FriendlyName": f"operator-{PARENT}",
                "StatusCallbackEvent": "participant-join",
                "ParticipantLabel": "caller",
                "CallSid": PARENT,
                "SequenceNumber": "1",
            },
        ).status_code == 204
        client.portal.call(app.state.switchboard.wait_idle)
        outbound_sid = app.state.switchboard.sessions[PARENT].outbound_sid
        assert outbound_sid == CALLEE_SID
        assert signed_post(
            client,
            settings,
            f"/calls/status/{PARENT}",
            {
                "AccountSid": settings.account_sid,
                "CallSid": outbound_sid,
                "CallStatus": "no-answer",
            },
        ).status_code == 204

        # 3. Twilio fetches /voicemail/{call_sid}: returns <Say voice=...> and <Record transcribe="true">.
        vm_resp = signed_post(
            client,
            settings,
            f"/voicemail/{PARENT}",
            {"AccountSid": settings.account_sid, "CallSid": PARENT},
        )
        assert vm_resp.status_code == 200
        vm_root = ElementTree.fromstring(vm_resp.text)
        vm_say = vm_root.find("./Say")
        assert vm_say is not None
        assert "Lab Phone" in vm_say.text
        assert vm_say.attrib["voice"] == "Polly.Matthew-Neural"
        record_tag = vm_root.find("./Record")
        assert record_tag is not None
        assert record_tag.attrib["transcribe"] == "true"
        assert record_tag.attrib["transcribeCallback"] == f"{settings.public_base_url}/voicemail/transcription/{PARENT}"

        # 4. Recording + Twilio voicemail transcription callbacks persist receipt and transcript.
        assert signed_post(
            client,
            settings,
            f"/voicemail/recording/{PARENT}",
            {
                "AccountSid": settings.account_sid,
                "CallSid": PARENT,
                "RecordingSid": RECORDING_SID,
                "RecordingSource": "RecordVerb",
                "RecordingStatus": "completed",
                "RecordingDuration": "14",
            },
        ).status_code == 204
        assert signed_post(
            client,
            settings,
            f"/voicemail/transcription/{PARENT}",
            {
                "AccountSid": settings.account_sid,
                "CallSid": PARENT,
                "TranscriptionSid": VM_TRANSCRIPTION_SID,
                "TranscriptionStatus": "completed",
                "TranscriptionText": "Hi, please call me back about Friday's lecture.",
                "RecordingSid": RECORDING_SID,
            },
        ).status_code == 204
        assert signed_post(
            client,
            settings,
            f"/voicemail/finished/{PARENT}",
            {"AccountSid": settings.account_sid, "CallSid": PARENT},
        ).status_code == 200

        # 5. Dashboard & exports expose the voicemail receipt, audio, and Twilio transcript.
        transcripts = client.get("/api/transcripts").json()
        assert transcripts["voicemail"]["voicemails"][0]["recording_status"] == "completed"
        export_json = client.get(f"/api/transcripts/{PARENT}/export?format=json").json()
        assert export_json["provider"] == "twilio"
        assert any(
            "Friday's lecture" in seg["text"] for seg in export_json["session"]["segments"]
        )
        audio_resp = client.get(f"/api/voicemails/{PARENT}/audio")
        assert audio_resp.status_code == 200
        assert audio_resp.content == fake_wav
        assert dialer.requested == [RECORDING_SID]
        saved = json.loads((tmp_path / "transcripts" / f"{PARENT}.json").read_text())
        assert saved["provider"] == "twilio"
