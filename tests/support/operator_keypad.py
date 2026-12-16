"""Shared fixtures and fakes for focused integration checks."""

import asyncio
import base64
import uuid

from config import Settings
from operator_service import OperatorSessions
from operator_service.controls import Keypad
from operator_service.routes import OperatorController
from operator_service.sessions import OWNER, REMOTE

OWNER_SID, REMOTE_SID = "CA" + "1" * 32, "CA" + "2" * 32
OWNER_STREAM, REMOTE_STREAM = "MZ" + "3" * 32, "MZ" + "4" * 32

SETTINGS = Settings(
    account_sid="AC" + "a" * 32,
    auth_token="test-token",
    public_base_url="https://operator.example",
    twilio_number="+12025550102",
    owner_number="+12025550101",
    allowed_destinations=("+12025550103",),
    operator_admin_token="operator-admin-token-32-characters-long",
)


class Socket:
    def __init__(self, controller, session_id, role, *, acknowledge=True, block=False):
        self.controller, self.session_id, self.role = controller, session_id, role
        self.sent, self.acknowledge, self.block = [], acknowledge, block

    async def send_json(self, message):
        if self.block:
            await asyncio.Event().wait()
        self.sent.append(message)
        if message["event"] == "mark" and self.acknowledge:
            await self.controller.mark(self.session_id, self.role, message["mark"]["name"], "played")

    def frames(self, marker):
        return [base64.b64decode(m["media"]["payload"]) for m in self.sent
                if m["event"] == "media" and base64.b64decode(m["media"]["payload"])[0] == marker]

    def marks(self):
        return [m["mark"]["name"] for m in self.sent if m["event"] == "mark"]


class Dialer:
    def __init__(self):
        self.created, self.ended = [], []

    async def create_leg(self, **kwargs):
        self.created.append(kwargs)
        return OWNER_SID if len(self.created) == 1 else REMOTE_SID

    async def end_call(self, sid):
        self.ended.append(sid)


class Harness:
    def __init__(self, tmp_path, *, acknowledge=True):
        self.dialer = Dialer()
        self.store = OperatorSessions(SETTINGS)
        self.output, self.starts, self.ends = [], [], []
        self.controller = OperatorController(
            SETTINGS, self.store, self.dialer,
            on_call_start=lambda s: self.starts.append(s.canonical_call_sid),
            on_call_end=lambda s: self.ends.append(s.id),
            on_output_audio=lambda *a: self.output.append(a),
            keypad_factory=lambda: Keypad(prefix_seconds=0.05, coalesce_seconds=0.05),
        )
        self.acknowledge = acknowledge

    async def joined(self):
        self.session, _ = await self.store.reserve_outbound(
            "+12025550103", "Discuss schedule", str(uuid.uuid4())
        )
        s = self.session
        await self.store.bind_call_sid(s.id, OWNER, OWNER_SID)
        await self.store.bind_call_sid(s.id, REMOTE, REMOTE_SID)
        await self.store.mark_owner_prompt(s.id)
        await self.store.begin_remote_dial(s.id)
        self.router = self.controller.router(s.id)
        self.owner = Socket(self.controller, s.id, OWNER)
        self.remote = Socket(self.controller, s.id, REMOTE, acknowledge=self.acknowledge)
        for role, socket, sid in ((OWNER, self.owner, OWNER_STREAM), (REMOTE, self.remote, REMOTE_STREAM)):
            self.router.channels[role].attach(socket, sid, 1, s.legs[role].counters)
            self.router.generations[role] = 1
            s.legs[role].stream_sid = sid
            s.legs[role].attached = True
        await self.controller.stream_started(s.id, REMOTE, REMOTE_STREAM)
        return s

    async def press(self, keys):
        for key in keys:
            await self.controller.dtmf(self.session.id, key)
            await asyncio.sleep(0)

    async def close(self):
        await self.store.close()


async def until(check, timeout=5):
    async with asyncio.timeout(timeout):
        while not check():
            await asyncio.sleep(0.01)
