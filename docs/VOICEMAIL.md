# Voicemail

When switchboard forwarding is configured (`TWILIO_NUMBER` and `CALLEE_NUMBER`) and `VOICEMAIL_ENABLED=true`, unanswered incoming calls are sent to voicemail instead of hanging up.

## How it works

When someone calls `TWILIO_NUMBER`, Phoney rings `CALLEE_NUMBER` for up to 20 seconds (25 seconds when voicemail is disabled). If the call is unanswered, busy, fails to dial, or times out before both people connect, Phoney redirects the caller to `/voicemail/{CallSid}`. Calls that already connected never fall back to voicemail.

Voicemail uses Twilio `<Say>` and `<Record>`. The caller hears a greeting using `GREETING_NAME`, `TWILIO_SAY_VOICE`, and `TWILIO_SAY_LANGUAGE`, then leaves a message after the beep. Recording ends when the caller presses `#`, is silent for 5 seconds, hangs up, or reaches `VOICEMAIL_MAX_SECONDS`.

When `TRANSCRIPTION_ENABLED=true`, `<Record>` sets `transcribe="true"` and sends the result to `/voicemail/transcription/{CallSid}` using Twilio's built-in transcription. No separate speech-to-text API key is needed.

Carrier voicemail on `CALLEE_NUMBER` can answer faster than the 20-second ring timeout. Phoney does not include an answering-machine detector, so carrier voicemail looks like an answered call.

## Configuration

Add these settings to `.env` (for the installed macOS service, edit its private `.env` as described in [Server and deployment](SERVER.md)):

```dotenv
VOICEMAIL_ENABLED=true
VOICEMAIL_MAX_SECONDS=120
VOICEMAIL_STORAGE_DIR=/absolute/path/to/voicemails
```

- `VOICEMAIL_ENABLED` defaults to `false`.
- `VOICEMAIL_MAX_SECONDS` defaults to `120` and accepts values from 2 to 600 seconds.
- `VOICEMAIL_STORAGE_DIR` must be an absolute path outside release directories.
- Optional: set `TRANSCRIPTION_ENABLED=true` and `TRANSCRIPT_STORAGE_DIR` to transcribe voicemails, and set `GREETING_NAME`, `TWILIO_SAY_VOICE` (default `Polly.Joanna-Neural`), or `TWILIO_SAY_LANGUAGE` (default `en-US`) to change the spoken greeting.

Make sure both `/voice` and `/status` webhooks are configured on your Twilio number so hangups during the greeting clean up right away:

```sh
.venv/bin/python scripts/configure_twilio.py --apply
```

## Routes and storage

Signed Twilio webhooks:

- `POST /voicemail/{CallSid}`: plays the greeting and returns `<Record>` TwiML.
- `POST /voicemail/finished/{CallSid}`: `<Record>` action URL; marks the receipt as processing and hangs up.
- `POST /voicemail/recording/{CallSid}`: recording status callback (`in-progress`, `completed`, `absent`, `failed`); saves the `recording_sid`, status, and duration.
- `POST /voicemail/transcription/{CallSid}`: `<Record>` transcription callback when `TRANSCRIPTION_ENABLED=true`.
- `POST /status`: caller status callback for hangup cleanup.

Dashboard and API routes (public unless `WORKSPACE_ACCESS_ENABLED=true`):

- `GET /api/voicemails`: returns recent voicemail receipts (up to 10; `/api/transcripts` also includes voicemail metadata).
- `GET /api/voicemails/{CallSid}/audio`: streams the completed Twilio WAV recording from the server without exposing Twilio credentials or recording URLs.

Each receipt is saved as JSON at `VOICEMAIL_STORAGE_DIR/<CallSid>.json` with `0600` permissions. It stores `call_sid`, `mode`, `reason`, `started_at`, `ended_at`, `recording_status`, `recording_sid`, `duration_seconds`, and `storage_error`. Caller phone numbers and Twilio URLs are not stored in the receipt. Late callbacks can restore a saved receipt even if it is outside the 10-item startup list. Saved files are not deleted automatically.

## Checking voicemail

1. Confirm `GET /health` reports `"voicemail_enabled": true`.
2. Call `TWILIO_NUMBER` from a phone different from `CALLEE_NUMBER`, leave `CALLEE_NUMBER` unanswered, speak a short message after the beep, and press `#`.
3. Open `/dashboard` (Voicemail tab) or `GET /api/voicemails` to verify the saved receipt, audio playback, and transcript (if enabled).
