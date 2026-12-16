"""Focused product and boundary checks for optional OpenAI-compatible summaries."""

import asyncio
import json

import httpx
from fastapi.testclient import TestClient

from app import create_app
from call_details import CallDetailsStore
from config import Settings
from llm_summary import OpenAICompatibleSummarizer
from transcription import storage

SID = "CA" + "a" * 32

DOCUMENT = {
    "call_sid": SID,
    "started_at": "2026-09-26T12:00:00+00:00",
    "schema_version": 1,
    "provider": "twilio",
    "model": "google",
    "stream_sid": "GT" + "b" * 32,
    "finish_reason": "",
    "storage_error": "",
    "ended_at": "2026-09-26T12:00:20+00:00",
    "status": "completed",
    "tracks": {
        name: {"meaning": meaning, "status": "completed", "error": "", "interim": ""}
        for name, meaning in (("inbound", "caller-input"), ("outbound", "caller-playback"))
    },
    "segments": [
        {
            "track": "inbound",
            "start_ms": 0,
            "end_ms": 5000,
            "text": "Please call tomorrow.",
            "id": "inbound-0",
            "confidence": 0.9,
        }
    ],
}


class FakeProvider:
    def __init__(self):
        self.calls = 0
        self.brief_calls = 0
        self.closed = False

    async def summarize(self, document):
        self.calls += 1
        return "Caller requested a callback tomorrow."

    async def summarize_brief(self, document):
        self.brief_calls += 1
        return "Caller requested a callback tomorrow."

    async def close(self):
        self.closed = True


def _settings(tmp_path, **overrides):
    defaults = dict(
        account_sid="AC" + "1" * 32,
        auth_token="test-auth",
        public_base_url="https://operator.example",
        transcription_enabled=True,
        transcript_storage_dir=str(tmp_path / "transcripts"),
        call_details_storage_dir=str(tmp_path / "details"),
        llm_enabled=True,
        llm_provider="openai-compatible",
        llm_api_key="private-llm-test-key",
        llm_base_url="https://llm.example/v1",
        llm_model="gpt-4o-mini",
        deploy_control_token="private-control-" * 3,
    )
    defaults.update(overrides)
    return Settings(**defaults)


def test_lifespan_worker_saves_optional_llm_summary_and_keeps_key_private(tmp_path):
    config = _settings(tmp_path)
    provider = FakeProvider()
    storage.save(config.transcript_storage_dir, DOCUMENT)
    app = create_app(config, summary_provider=provider)
    with TestClient(app) as client:
        client.portal.call(app.state.summaries.run_once)

        async def settled():
            for _ in range(100):
                if app.state.call_details.snapshot([DOCUMENT])["calls"][0]["summary"]:
                    return
                await asyncio.sleep(0.01)

        client.portal.call(settled)
        result = client.get("/api/transcripts")
        record = result.json()["call_details"]["calls"][0]
        assert record["summary"]["source"] == "llm"
        assert record["summary"]["model"] == config.llm_model
        assert record["summary_status"] == "completed"
        assert config.llm_api_key not in result.text
        health = client.get("/health").json()
        assert health["summaries_enabled"] is True
        assert health["llm_enabled"] is True
        client.portal.call(app.state.summaries.run_once)
        assert provider.calls == provider.brief_calls == 1
        paired = client.get("/api/transcripts").json()["call_details"]["calls"][0]
        assert paired["brief_summary_status"] == "completed"
        assert paired["brief_summary"]["source"] == "llm"
        client.portal.call(app.state.summaries.run_once)
        assert provider.calls == provider.brief_calls == 1
    assert provider.closed
    assert CallDetailsStore(config.call_details_storage_dir).snapshot([DOCUMENT])["calls"][0]["summary"] == record["summary"]
    assert CallDetailsStore(config.call_details_storage_dir).snapshot([DOCUMENT])["calls"][0]["brief_summary"] == paired["brief_summary"]


def test_openai_compatible_summarizer_http_contract_and_disabled_default(tmp_path):
    disabled = _settings(tmp_path, llm_enabled=False, llm_api_key="")
    app = create_app(disabled)
    with TestClient(app) as client:
        health = client.get("/health").json()
        assert health["llm_enabled"] is False
        assert "summaries_enabled" not in health

    captured = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append((str(request.url), dict(request.headers), json.loads(request.content)))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": "Caller asked Operator for a callback tomorrow.",
                        },
                    }
                ]
            },
            headers={"content-encoding": "identity"},
        )

    enabled = _settings(tmp_path)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            summarizer = OpenAICompatibleSummarizer(enabled, client=http)
            detailed = await summarizer.summarize(DOCUMENT)
            brief = await summarizer.summarize_brief(DOCUMENT)
            assert detailed == "Caller asked Operator for a callback tomorrow."
            assert brief == "Caller asked Operator for a callback tomorrow."

    asyncio.run(run())
    assert len(captured) == 2
    assert captured[0][0] == "https://llm.example/v1/chat/completions"
    assert captured[0][1]["authorization"] == "Bearer private-llm-test-key"
    assert captured[0][2]["model"] == "gpt-4o-mini"
