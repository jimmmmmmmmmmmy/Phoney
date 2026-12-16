"""Choose a carrier once per conversation and retain it for every call leg."""

import re


class RoutedLegs:
    def __init__(self, twilio, telnyx, store):
        self.twilio = twilio
        self.telnyx = telnyx
        self.store = store
        self._providers = {}

    def __getattr__(self, name):
        # Native conference and browser SDK operations belong to Twilio.
        return getattr(self.twilio, name)

    def _backend(self, provider):
        if provider == "telnyx":
            if self.telnyx is None:
                raise ValueError("Telnyx is unavailable")
            return self.telnyx
        return self.twilio

    def _for_call(self, sid):
        provider = self._providers.get(sid)
        if provider is None:
            for session in self.store.sessions.values():
                if any(leg.call_sid == sid for leg in session.legs.values()):
                    provider = session.provider
                    break
        return self._backend(provider or "twilio")

    async def create_leg(self, **kwargs):
        match = re.search(r"/twilio/status/([0-9a-f]{32})/(?:owner|remote)$",
                          kwargs.get("status_callback", ""))
        session = self.store.find(match.group(1)) if match else None
        provider = session.provider if session is not None else "twilio"
        sid = await self._backend(provider).create_leg(**kwargs)
        self._providers[sid] = provider
        return sid

    async def end_call(self, call_sid):
        await self._for_call(call_sid).end_call(call_sid)
        self._providers.pop(call_sid, None)

    async def replace_twiml(self, call_sid, twiml):
        return await self._for_call(call_sid).replace_twiml(call_sid, twiml)

    async def read_status(self, call_sid):
        return await self._for_call(call_sid).read_status(call_sid)

    async def send_digits(self, call_sid, digits):
        return await self._for_call(call_sid).send_digits(call_sid, digits)

    async def recording_audio(self, recording_sid):
        if self.telnyx is not None and self.telnyx.has_recording(recording_sid):
            return await self.telnyx.recording_audio(recording_sid)
        return await self.twilio.recording_audio(recording_sid)
