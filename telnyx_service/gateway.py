"""A no-retry Call Control facade for the operator's existing call-leg API.

TwiML is an internal call-plan format only. Telnyx receives Voice API commands,
so L16 16 kHz streaming never passes through TeXML or an 8 kHz μ-law codec.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import re
import time
import uuid
import xml.etree.ElementTree as ET
from collections import OrderedDict
from dataclasses import dataclass, field
from urllib.parse import quote, urlencode, urlsplit, urlunsplit

import httpx

E164 = re.compile(r"\+[1-9][0-9]{7,14}\Z")
ROLES = frozenset({"owner", "remote"})
TERMINAL = frozenset({"completed", "busy", "no-answer", "failed", "canceled"})
MAX_CALLS = 2048
PREFERRED_CODECS = "OPUS,AMR-WB,G722,PCMU,PCMA"


def virtual_sid(value: str, prefix="CA") -> str:
    """Keep provider-native UUIDs stable through existing storage SID contracts."""
    if not isinstance(value, str) or not value or len(value) > 256:
        raise ValueError("Invalid Telnyx identifier")
    try:
        identifier = uuid.UUID(value)
    except ValueError:
        identifier = uuid.uuid5(uuid.NAMESPACE_URL, "telnyx:" + prefix + ":" + value)
    return prefix + identifier.hex


@dataclass
class CallPlan:
    session_id: str = ""
    role: str = ""
    stream_url: str = ""
    generation: str = ""
    token: str = ""
    actions: list[tuple[str, dict]] = field(default_factory=list)

    def state(self, *, revision=0, step=-1):
        body = json.dumps({"phoney": 1, "session": self.session_id, "role": self.role,
                           "url": self.stream_url, "generation": self.generation,
                           "token": self.token, "actions": self.actions,
                           "revision": revision, "step": step}, separators=(",", ":"))
        if len(body.encode()) > 8192:
            raise ValueError("Telnyx call plan too large")
        return base64.b64encode(body.encode()).decode("ascii")


def parse_plan(twiml: str, public_base: str) -> CallPlan:
    if not isinstance(twiml, str) or len(twiml.encode()) > 16_384 or "<!" in twiml:
        raise ValueError("Invalid call plan")
    root = ET.fromstring(twiml)
    if root.tag != "Response":
        raise ValueError("Invalid call plan root")
    plan = CallPlan()
    for element in root:
        if element.tag == "Say":
            text = "".join(element.itertext()).strip()
            if not text or len(text) > 3000:
                raise ValueError("Invalid spoken prompt")
            plan.actions.append(("speak", {"payload": text, "payload_type": "text",
                                           "voice": "Telnyx.KokoroTTS.af", "language": "en-US"}))
        elif element.tag == "Play" and "digits" in element.attrib:
            digits = element.attrib["digits"]
            if not re.fullmatch(r"[0-9*#wW]{1,128}", digits):
                raise ValueError("Invalid DTMF digits")
            plan.actions.append(("send_dtmf", {"digits": digits}))
        elif element.tag == "Gather":
            prompt = " ".join("".join(child.itertext()).strip() for child in element if child.tag == "Say")
            if not prompt or len(prompt) > 3000 or any(child.tag != "Say" for child in element):
                raise ValueError("Unsupported Telnyx gather")
            count = int(element.attrib.get("numDigits", "1"))
            timeout = int(element.attrib.get("timeout", "5"))
            if not 1 <= count <= 128 or not 1 <= timeout <= 60:
                raise ValueError("Invalid gather bounds")
            plan.actions.append(("gather_using_speak", {
                "payload": prompt, "payload_type": "text", "voice": "Telnyx.KokoroTTS.af",
                "language": "en-US", "minimum_digits": count, "maximum_digits": count,
                "maximum_tries": 1, "timeout_millis": timeout * 1000,
                "terminating_digit": element.attrib.get("finishOnKey", ""),
                "valid_digits": "0123456789*#"}))
        elif element.tag == "Connect":
            stream = element.find("Stream")
            if stream is None or len(element) != 1:
                raise ValueError("Unsupported Telnyx connection")
            url = urlsplit(stream.attrib.get("url", ""))
            base = urlsplit(public_base)
            parts = url.path.strip("/").split("/")
            if (url.scheme != "wss" or url.netloc != base.netloc or url.query or url.fragment
                    or len(parts) != 3 or parts[0] != "media" or parts[2] not in ROLES
                    or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", parts[1])):
                raise ValueError("Invalid Telnyx media URL")
            params = {child.attrib.get("name"): child.attrib.get("value", "") for child in stream
                      if child.tag == "Parameter"}
            generation, token = params.get("generation", ""), params.get("token", "")
            if (not generation.isascii() or not generation.isdecimal() or len(generation) > 9
                    or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", token)):
                raise ValueError("Invalid stream credentials")
            plan.session_id, plan.role = parts[1:]
            plan.generation, plan.token = generation, token
            plan.stream_url = urlunsplit(("wss", url.netloc,
                f"/telnyx-media/{plan.session_id}/{plan.role}/",
                urlencode({"generation": generation, "token": token}), ""))
            plan.actions.append(("streaming_start", {}))
        elif element.tag in {"Pause", "Redirect"} and plan.stream_url:
            # These are Twilio's transport-recovery tail. Signed Telnyx events
            # rotate the same bounded stream token directly instead.
            continue
        elif element.tag == "Hangup":
            plan.actions.append(("hangup", {}))
        elif element.tag == "Record":
            maximum = int(element.attrib.get("maxLength", "120"))
            if not 2 <= maximum <= 600 or element.attrib.get("finishOnKey", "#") != "#":
                raise ValueError("Invalid Telnyx recording bounds")
            plan.actions.append(("record_start", {"format": "wav", "channels": "single",
                "recording_track": "inbound", "play_beep": element.attrib.get("playBeep", "true") == "true",
                "max_length": maximum, "timeout_secs": 0, "transcription": False}))
        else:
            raise ValueError("Unsupported Telnyx call-plan action: " + element.tag)
    if not plan.actions:
        raise ValueError("Empty Telnyx call plan")
    return plan


def restore_plan(state, public_base) -> CallPlan | None:
    if not isinstance(state, str) or not state or len(state) > 12_000:
        return None
    try:
        value = json.loads(base64.b64decode(state, validate=True))
        if not isinstance(value, dict) or value.get("phoney") != 1:
            return None
        plan = CallPlan(value["session"], value["role"], value["url"], value["generation"],
                        value["token"], [tuple(action) for action in value["actions"]])
        base, url = urlsplit(public_base), urlsplit(plan.stream_url)
        if (plan.role not in ROLES or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", plan.session_id)
                or url.scheme != "wss" or url.netloc != base.netloc
                or url.path != f"/telnyx-media/{plan.session_id}/{plan.role}/"
                or not isinstance(plan.generation, str) or not plan.generation.isdecimal()
                or not isinstance(plan.token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", plan.token)
                or len(plan.actions) > 8
                or any(len(a) != 2 or a[0] not in {"speak", "send_dtmf", "gather_using_speak",
                           "streaming_start", "hangup", "record_start"} or not isinstance(a[1], dict) for a in plan.actions)):
            return None
        return plan
    except (KeyError, TypeError, ValueError, binascii.Error):
        return None


@dataclass
class TelnyxCall:
    sid: str
    control_id: str
    leg_id: str
    plan: CallPlan | None = None
    status: str = "initiated"
    duration: int | None = None
    revision: int = 0
    next_action: int = 0
    waiting: str = ""
    stream_id: str = ""
    stream_active: bool = False
    recording: bool = False
    expected_stops: int = 0
    changed: float = field(default_factory=time.monotonic)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    recovery: asyncio.Task | None = field(default=None, repr=False)


class TelnyxLegs:
    def __init__(self, settings, *, transport=None):
        self.settings, self.transport = settings, transport
        self.calls: OrderedDict[str, TelnyxCall] = OrderedDict()
        self.events = None

    async def _request(self, method, path, payload=None):
        # Default HTTPX transport does not retry. Dial is issued exactly once;
        # a network timeout must reconcile through the signed client_state.
        async with httpx.AsyncClient(base_url="https://api.telnyx.com/v2/",
                headers={"Authorization": "Bearer " + self.settings.telnyx_api_key},
                timeout=10, follow_redirects=False, transport=self.transport) as client:
            response = await client.request(method, path, json=payload)
            response.raise_for_status()
            result = response.json()
        if not isinstance(result, dict) or not isinstance(result.get("data"), dict):
            raise ValueError("Invalid Telnyx API response")
        return result["data"]

    def bind(self, payload: dict, plan=None) -> TelnyxCall:
        leg_id, control_id = payload.get("call_leg_id"), payload.get("call_control_id")
        sid = virtual_sid(leg_id)
        if (not isinstance(control_id, str) or not 1 <= len(control_id) <= 1024
                or any(ord(c) < 32 for c in control_id)):
            raise ValueError("Invalid call control ID")
        call = self.calls.get(sid)
        if call is not None:
            if call.control_id != control_id:
                raise ValueError("Conflicting Telnyx call identifiers")
            if call.plan is None and plan is not None:
                call.plan = plan
            return call
        # Keep terminal call mappings for duplicate events; never evict a live
        # call merely to admit a webhook with a previously unseen identifier.
        if len(self.calls) >= MAX_CALLS:
            for old_sid, old in tuple(self.calls.items()):
                if old.status in TERMINAL:
                    del self.calls[old_sid]
                    break
            else:
                raise ValueError("Telnyx call capacity reached")
        call = TelnyxCall(sid, control_id, leg_id, plan)
        self.calls[sid] = call
        return call

    def get(self, sid):
        try:
            return self.calls[sid]
        except KeyError:
            raise ValueError("Unknown Telnyx call") from None

    async def _action(self, call, action, payload=None, *, key=None):
        body = dict(payload or {})
        body["command_id"] = str(uuid.uuid5(uuid.NAMESPACE_URL,
            f"phoney:{call.leg_id}:{call.revision}:{key or action}"))
        if call.plan is not None:
            body["client_state"] = call.plan.state(revision=call.revision, step=call.next_action - 1)
        return await self._request("POST", f"calls/{quote(call.control_id, safe='')}/actions/{action}", body)

    def stream_parameters(self, plan):
        return {"stream_url": plan.stream_url, "stream_track": "inbound_track",
                "stream_codec": "L16", "stream_bidirectional_mode": "rtp",
                "stream_bidirectional_codec": "L16", "stream_bidirectional_sampling_rate": 16000,
                "stream_bidirectional_target_legs": "self", "stream_auth_token": plan.token,
                "custom_parameters": [{"name": "generation", "value": plan.generation},
                                      {"name": "token", "value": plan.token}]}

    async def create_leg(self, *, to, twiml, status_callback, caller_number="", call_token=""):
        if not E164.fullmatch(to) or not E164.fullmatch(self.settings.telnyx_number):
            raise ValueError("Invalid Telnyx telephone number")
        plan = parse_plan(twiml, self.settings.public_base_url)
        if not plan.session_id or not self.settings.telnyx_connection_id:
            raise ValueError("Telnyx Call Control application is not configured")
        body = {"connection_id": self.settings.telnyx_connection_id, "to": to,
                "from": self.settings.telnyx_number, "timeout_secs": 25, "retry_on_timeout": False,
                "time_limit_secs": max(30, min(14400, int(self.settings.max_call_seconds))),
                "webhook_url": self.settings.public_base_url + "/telnyx/events",
                "webhook_url_method": "POST", "client_state": plan.state(),
                "command_id": str(uuid.uuid4()), "preferred_codecs": PREFERRED_CODECS}
        payload = await self._request("POST", "calls", body)
        return self.bind(payload, plan).sid

    async def answer(self, call_sid):
        call = self.get(call_sid)
        return await self._action(call, "answer", {"preferred_codecs": PREFERRED_CODECS})

    async def end_call(self, call_sid):
        call = self.get(call_sid)
        if call.status in TERMINAL:
            return
        if call.recovery is not None:
            call.recovery.cancel()
        try:
            await self._action(call, "hangup")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in {404, 410}:
                raise
        call.status = "completed"

    async def replace_twiml(self, call_sid, twiml):
        call = self.get(call_sid)
        plan = parse_plan(twiml, self.settings.public_base_url)
        async with call.lock:
            if call.status in TERMINAL:
                return
            if call.plan is not None and not plan.session_id:
                plan.session_id, plan.role = call.plan.session_id, call.plan.role
            call.revision += 1
            call.next_action, call.waiting = 0, ""
            call.plan = plan
            if call.stream_active:
                call.expected_stops += 1
                await self._action(call, "streaming_stop")
                call.stream_active = False
            if call.status == "in-progress":
                await self.advance(call)

    async def advance(self, call):
        """Run immediate commands, pausing only for signed speech/gather events."""
        if call.plan is None or call.status != "in-progress" or call.waiting:
            return
        while call.next_action < len(call.plan.actions):
            index = call.next_action
            action, body = call.plan.actions[index]
            call.next_action += 1
            if action == "streaming_start":
                body = self.stream_parameters(call.plan)
            if action in {"speak", "gather_using_speak"}:
                call.waiting = "call.speak.ended" if action == "speak" else "call.gather.ended"
            elif action == "record_start":
                call.waiting, call.recording = "call.recording.saved", True
            await self._action(call, action, body, key=f"{index}:{action}")
            if action == "streaming_start":
                call.stream_active = True
            elif action == "hangup":
                # The signed hangup event owns terminal session bookkeeping.
                # Setting a terminal status here would suppress that callback.
                return
            if call.waiting:
                return

    async def send_digits(self, call_sid, digits):
        if not isinstance(digits, str) or not re.fullmatch(r"[0-9*#wW]{1,128}", digits):
            raise ValueError("Invalid DTMF digits")
        call = self.get(call_sid)
        if call.status != "in-progress":
            raise ValueError("Telnyx call is not answered")
        await self._action(call, "send_dtmf", {"digits": digits}, key="digits:" + str(uuid.uuid4()))

    def has_recording(self, recording_sid):
        from .recordings import recording_path
        path = recording_path(self.settings, recording_sid)
        return path is not None and path.is_file()

    async def recording_audio(self, recording_sid):
        from .recordings import read_recording
        return await asyncio.to_thread(read_recording, self.settings, recording_sid)

    async def read_status(self, call_sid):
        call = self.get(call_sid)
        if call.status in TERMINAL:
            return {"status": call.status, "duration_seconds": call.duration}
        try:
            data = await self._request("GET", f"calls/{quote(call.control_id, safe='')}")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in {404, 410}:
                raise
            return {"status": "completed", "duration_seconds": call.duration}
        raw = data.get("call_duration")
        duration = raw if type(raw) is int and 0 <= raw <= 999999 else call.duration
        # Telnyx reports is_alive=false while dialing; only end_time proves a
        # finished call. Treating false alone as terminal would hang up ringing.
        status = "completed" if data.get("end_time") and data.get("is_alive") is False else call.status
        return {"status": status, "duration_seconds": duration}
