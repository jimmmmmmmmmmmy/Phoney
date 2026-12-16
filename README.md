# Phoney (`twilio-only` branch)

A Twilio-only build of Phoney for telephony, call bridging, voicemail, recordings, live/voicemail transcription, and the call dashboard. Everything required to answer calls, forward/bridge callers, record voicemails, transcribe speech, and serve the web dashboard runs using **only Twilio credentials**—no Telnyx, Deepgram, ElevenLabs, Gemini, or Modulate accounts are needed.

## What `twilio-only` keeps vs. removes

### Kept (Twilio-native)
- **Inbound call answering & bridging:** Twilio Voice webhooks (`/voice`, `/status`) using configurable Twilio `<Say>` (Amazon Polly / Google voices via `TWILIO_SAY_VOICE`) and `<Dial><Conference>` switchboard forwarding (`CALLEE_NUMBER`) or the two-leg operator bridge (`OWNER_NUMBER`).
- **Voicemail with Twilio recording & transcription:** Unanswered calls redirect to `/voicemail/{call_sid}` using Twilio `<Say>` and `<Record>`, with signed recording callbacks (`/voicemail/recording/{call_sid}`), audio playback (`/api/voicemails/{call_sid}/audio`), and Twilio-native `<Record transcribe="true">` transcripts (`/voicemail/transcription/{call_sid}`).
- **Twilio-native Real-Time Transcription:** `<Start><Transcription>` webhooks (`/transcription/events/{call_sid}`) using Twilio's built-in transcription engine (`TWILIO_TRANSCRIPTION_ENGINE`, default `google`), stored as private JSON files and visible in the live dashboard and exports.
- **Passive local WAV recording & playback:** Twilio `<Start><Stream>` capture (`MEDIA_CAPTURE_ENABLED`) and stereo/mono dashboard playback (`/api/recordings/{call_sid}/audio`).
- **Dashboard, call history, contacts, and health check:** `/dashboard`, `/api/transcripts`, `/api/recordings`, `/api/voicemails`, `/api/workspace`, `/api/notifications`, and `/health` (reports `"telephony_provider": "twilio"` and `"speech_provider": "twilio"`).
- **Twilio Browser Voice SDK & native conference (opt-in):** Browser calling via Twilio Voice JS SDK (`BROWSER_VOICE_ENABLED`) and native Twilio conference mode (`NATIVE_CONFERENCE_ENABLED`).
- **Optional LLM summaries (OFF by default):** When `LLM_ENABLED=true`, post-call summaries use a generic OpenAI-compatible Chat Completions endpoint (`LLM_PROVIDER=openai-compatible`, compatible with OpenAI, local Ollama, vLLM, OpenRouter, or Gemini's OpenAI-compatible API). With `LLM_ENABLED=false`, the entire telephony, voicemail, recording, transcription, and dashboard stack works with no LLM configured.
- **Deployment supervisor:** `scripts/deploy.py` remains intact with unchanged default behavior (see [docs/SERVER.md](docs/SERVER.md)).

### Removed on `twilio-only`
- **Telnyx telephony provider:** `telnyx_service/`, `telephony.py`, `scripts/configure_telnyx.py`, `TELNYX_*` settings, and multi-carrier switching.
- **ElevenLabs / voice cloning / cloned-voice takeover:** `voice_stack/tts.py`, `voice_stack/design.py`, `agent_registry/provider.py`, cloned-voice `#1-#9` takeover, conversational AI voicemail agent, and voice enrollment CLI scripts.
- **Deepgram direct WebSocket STT:** replaced by Twilio-native Real-Time Transcription (`<Start><Transcription>`) and Twilio `<Record transcribe="true">`.
- **Modulate synthetic-voice detection:** `partner_detection/`, `/api/detection/*`, automatic AI takeover, and detection backfill scripts.
- **Required Gemini dependency:** `gemini_summary.py` and `voice_stack/agent.py` removed; post-call summaries are optional behind `LLM_ENABLED=false`.

## Exact credentials needed

### Required (Twilio only)
1. **`TWILIO_ACCOUNT_SID`** — Your Twilio Account SID (`AC...`), from the Twilio Console.
2. **`TWILIO_AUTH_TOKEN`** — Your Twilio Auth Token (used for REST calls and mandatory `X-Twilio-Signature` webhook verification).
3. **`TWILIO_NUMBER`** — A voice-capable E.164 phone number in your Twilio account (required to receive or dial calls; the server can still boot and serve `/health` and `/dashboard` without it).

### Optional Twilio credentials (only if enabling Browser Voice SDK or API-key auth)
4. **`TWILIO_API_KEY`** (`SK...`) and **`TWILIO_API_SECRET`** — Optional for standard calling; required if `BROWSER_VOICE_ENABLED=true`.
5. **`TWILIO_CONFERENCE_APP_SID`** (`AP...`) / **`TWILIO_BROWSER_APP_SID`** (`AP...`) — Required only if enabling `NATIVE_CONFERENCE_ENABLED=true` or `BROWSER_VOICE_ENABLED=true`.

### Optional non-Twilio credentials (OFF by default)
- **`LLM_API_KEY`** (with `LLM_ENABLED=true`, `LLM_BASE_URL`, `LLM_MODEL`) — Only needed if you want automatic post-call transcript summaries. You can point `LLM_BASE_URL` at a free local Ollama server (`http://127.0.0.1:11434/v1`) or any OpenAI-compatible API.
- **Database:** None required. By default Phoney runs with **no PostgreSQL database** (in-memory/file mode, or local SQLite when `WORKSPACE_STORAGE_DIR` is set). Local PostgreSQL (`DATABASE_URL`) is purely optional.

## Quick start (local, no database required)

1. **Create a virtual environment and install dependencies:**
   ```sh
   python3 -m venv .venv
   .venv/bin/python -m pip install -r requirements.txt
   ```
   (Install `requirements-dev.txt` as well to run tests.)

2. **Create `.env` from `.env.example`:**
   ```sh
   cp .env.example .env
   ```
   Fill in `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, and `TWILIO_NUMBER`.
   - For local-only testing (dashboard + `/health` without a public tunnel), leave `PUBLIC_BASE_URL` blank (defaults to `http://127.0.0.1:8000`).
   - For live Twilio calls, expose port `8000` over HTTPS (e.g. ngrok or Cloudflare Tunnel), set `PUBLIC_BASE_URL=https://...`, and point your Twilio number's Voice webhook to `POST <PUBLIC_BASE_URL>/voice` and Status callback to `POST <PUBLIC_BASE_URL>/status` (or run `.venv/bin/python scripts/configure_twilio.py --apply`).
   - Optional local persistence without PostgreSQL: set absolute private directories for `WORKSPACE_STORAGE_DIR`, `CALL_DETAILS_STORAGE_DIR`, `TRANSCRIPT_STORAGE_DIR` (with `TRANSCRIPTION_ENABLED=true`), `VOICEMAIL_STORAGE_DIR` (with `VOICEMAIL_ENABLED=true`), and/or `MEDIA_STORAGE_DIR` (with `MEDIA_CAPTURE_ENABLED=true`).

3. **Run the app:**
   ```sh
   .venv/bin/python -m uvicorn main:app --host 127.0.0.1 --port 8000
   ```
   Verify health:
   ```sh
   curl http://127.0.0.1:8000/health
   ```
   Open the dashboard at `http://127.0.0.1:8000/dashboard`.

4. **Run the offline test suite:**
   ```sh
   .venv/bin/python -m pytest -q
   ```

## Storage & workspace auth

- **Zero-DB / local file + SQLite mode (default):** Leave `DATABASE_URL` empty. Set `WORKSPACE_STORAGE_DIR` to an absolute directory to persist contacts, agent drafts, and notifications in local SQLite (`0600`), or leave it empty to run without workspace persistence.
- **Optional PostgreSQL + PIN gate:** Set `DATABASE_URL=postgresql://...` (local PostgreSQL only) and optionally enable the 6-digit PIN gate (`WORKSPACE_ACCESS_ENABLED=true` after running `scripts/workspace_access.py`). See [docs/WORKSPACE_STORAGE.md](docs/WORKSPACE_STORAGE.md).

## Documentation

- Deployment & server operations: [docs/SERVER.md](docs/SERVER.md) (Telnyx sections are removed on this branch; `scripts/deploy.py` works unchanged).
- Voicemail, browser calling, and native conferences: [docs/VOICEMAIL.md](docs/VOICEMAIL.md), [docs/BROWSER_CALLING.md](docs/BROWSER_CALLING.md), [docs/NATIVE_CONFERENCE.md](docs/NATIVE_CONFERENCE.md).
- Testing guide: [docs/TESTING.md](docs/TESTING.md).
