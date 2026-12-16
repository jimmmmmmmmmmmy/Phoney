"""Focused product and boundary checks; test helpers live in support."""

import asyncio
from dataclasses import replace

from operator_service import OperatorSessions
from operator_service.routes import OperatorController
from operator_service.sessions import CONNECTED, HUMAN, OWNER, REMOTE

from support.operator_keypad import (
    Dialer,
    Harness,
    OWNER_STREAM,
    REMOTE_SID,
    REMOTE_STREAM,
    SETTINGS,
    Socket,
    until,
)


def test_owner_keypad_routes_ivr_digits_and_keeps_human_mode(tmp_path):
    async def run():
        h = Harness(tmp_path)
        sent_ivr = []
        async def capture_digits(session_id, digits):
            sent_ivr.append((session_id, digits))
        h.controller.digit_sender = capture_digits
        s = await h.joined()
        await h.press("234")
        await until(lambda: len(sent_ivr) == 1)
        assert sent_ivr == [(s.id, "234")]
        await h.press("##")
        await until(lambda: len(sent_ivr) == 2)
        assert sent_ivr[-1] == (s.id, "#")
        # Cloned-voice takeover is disabled on twilio-only; #1 leaves human relay active.
        await h.press("#1")
        assert s.mode == HUMAN
        await h.close()

    asyncio.run(run())


def test_inbound_bridge_binds_existing_caller_and_dials_only_owner(tmp_path):
    async def run():
        settings = replace(
            SETTINGS,
            operator_inbound_enabled=True,
            agent_management_enabled=True,
            media_capture_enabled=True,
            transcription_enabled=True,
            media_storage_dir=str(tmp_path / "capture"),
            transcript_storage_dir=str(tmp_path / "transcripts"),
            workspace_storage_dir=str(tmp_path / "workspace"),
            allowed_destinations=(),
        )
        store = OperatorSessions(settings)
        dialer = Dialer()
        starts = []
        controller = OperatorController(
            settings, store, dialer, on_call_start=lambda s: starts.append(s.canonical_call_sid)
        )
        session = await controller.start_inbound(REMOTE_SID, "+12025550199")
        await until(lambda: len(dialer.created) == 1)
        assert dialer.created[0]["to"] == SETTINGS.owner_number
        twiml = controller.inbound_twiml(session)
        assert "<Connect>" in twiml
        assert "<Transcription" in twiml
        router = controller.router(session.id)
        for role, sid in ((OWNER, OWNER_STREAM), (REMOTE, REMOTE_STREAM)):
            router.channels[role].attach(Socket(controller, session.id, role), sid, 1, session.legs[role].counters)
            session.legs[role].stream_sid = sid
        await controller.stream_started(session.id, REMOTE, REMOTE_STREAM)
        await controller.stream_started(session.id, OWNER, OWNER_STREAM)
        await controller.dtmf(session.id, "1")
        assert session.phase == CONNECTED and session.mode == HUMAN
        assert len(dialer.created) == 1 and starts == [REMOTE_SID]
        assert await controller.start_inbound(REMOTE_SID, "+12025550199") is session
        await store.close()

    asyncio.run(run())
