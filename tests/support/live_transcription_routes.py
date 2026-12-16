"""Shared fixtures and fakes for Twilio Real-Time Transcription route checks."""

from contextlib import contextmanager
from dataclasses import replace

from fastapi.testclient import TestClient

from app import create_app
from support.media_webhooks import Gateway, SETTINGS
from support.transcription import until


@contextmanager
def live_client(tmp_path):
    settings = replace(
        SETTINGS,
        media_capture_enabled=True,
        media_storage_dir=str(tmp_path / "captures"),
        transcription_enabled=True,
        transcript_storage_dir=str(tmp_path / "transcripts"),
    )
    gateway = Gateway()
    app = create_app(settings, gateway=gateway)
    with TestClient(app, base_url=settings.public_base_url) as client:
        yield client, settings, gateway


def wait_for(client, predicate):
    client.portal.call(until, predicate)


def final_session(client):
    return client.app.state.transcription.snapshot()["sessions"][0]
