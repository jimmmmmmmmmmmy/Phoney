# Browser calling

Browser calling lets an authenticated owner place outbound calls from the dashboard using the browser microphone and speaker with Twilio's Voice JavaScript SDK. Audio goes directly between the browser and a Twilio conference (preferring Opus and falling back to PCMU) instead of passing through Python.

## Configuration

Browser calling is off by default (`BROWSER_VOICE_ENABLED=false`) and is separate from `NATIVE_CONFERENCE_ENABLED`. It requires `PUBLIC_BASE_URL` over HTTPS and the operator bridge settings (`TWILIO_NUMBER`, `OWNER_NUMBER`, `OPERATOR_ADMIN_TOKEN`, and `ALLOWED_DESTINATIONS` or `ALLOWED_DESTINATION_COUNTRIES=US`).

1. Create a Twilio Standard API key and secret in your Twilio account. Restricted API keys cannot mint Voice SDK tokens.
2. Create a browser TwiML App with Voice Request URL `POST <PUBLIC_BASE_URL>/twilio/browser-voice` and Status Callback URL `POST <PUBLIC_BASE_URL>/twilio/browser-status`.
3. Create a separate conference TwiML App with Voice Request URL `POST <PUBLIC_BASE_URL>/twilio/native-agent`. Both Apps must belong to the same Twilio account and have different SIDs.
4. Add the settings to `.env`:

```dotenv
BROWSER_VOICE_ENABLED=true
TWILIO_API_KEY=SKxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
TWILIO_API_SECRET=replace_with_secret
TWILIO_BROWSER_APP_SID=APxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
TWILIO_CONFERENCE_APP_SID=APyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyy
```

5. Sync and verify the Twilio number and both TwiML Apps (pass `--env-file` if targeting the installed macOS service, see [Server and deployment](SERVER.md)):

```sh
.venv/bin/python scripts/configure_twilio.py --apply
```

## How it works

When a browser call starts, `POST /api/sessions/{session_id}/browser-token` (owner or admin authenticated) returns an outbound-only Voice SDK access token for identity `phoney_<session_id>` and a one-use session nonce. Incoming SDK calls are disabled, and the token lasts `MAX_CALL_SECONDS` plus 5 minutes (capped at 24 hours).

When the SDK connects, `POST /twilio/browser-voice` checks the Twilio signature, identity, App SID, and nonce before joining the browser to the conference and dialing the allowed destination. A token cannot be used to dial arbitrary numbers.

If capture or transcription is enabled, passive observer streams still use 8 kHz mu-law. The browser posts SDK call-quality stats (codec, RTT, jitter, packet loss, and MOS) to `POST /api/sessions/{session_id}/browser-quality`, which the owner can inspect at `GET /api/calls/{CallSid}/quality`.

## Checking browser calling

1. Confirm `GET /health` reports `"browser_voice_enabled": true`.
2. Unlock the dashboard, start a call to an allowlisted destination (for example `+15550100100`), allow microphone access, and check two-way audio.
3. Hang up from the phone on one test call and from the browser on another to confirm both legs end cleanly.
