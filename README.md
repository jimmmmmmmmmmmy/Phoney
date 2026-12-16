# Phoney

Phoney is a FastAPI phone app on Twilio that answers calls, forwards or bridges callers, records voicemail, transcribes calls with Twilio's built-in transcription, and shows calls, voicemails, and recordings in a web dashboard. Optional post-call summaries work with any OpenAI-compatible API and are off by default.

## Requirements

- Python 3
- A Twilio account with a voice-capable phone number

## Setup

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
cp .env.example .env
```

Edit `.env` and fill in `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, and `TWILIO_NUMBER`. `TWILIO_API_KEY` and `TWILIO_API_SECRET` are optional and only needed for browser calling. No database is needed by default.

## Running

```sh
.venv/bin/python -m uvicorn main:app --host 127.0.0.1 --port 8000
```

Check `http://127.0.0.1:8000/health` and open `http://127.0.0.1:8000/dashboard`.

For real calls, expose port 8000 over HTTPS with ngrok or Cloudflare Tunnel and set `PUBLIC_BASE_URL` in `.env`. Point your Twilio number's voice webhook to `POST <PUBLIC_BASE_URL>/voice` and status callback to `POST <PUBLIC_BASE_URL>/status`, or run:

```sh
.venv/bin/python scripts/configure_twilio.py --apply
```

## Tests

```sh
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
```

## Docs

- [Server and deployment](docs/SERVER.md)
- [Voicemail](docs/VOICEMAIL.md)
- [Browser calling](docs/BROWSER_CALLING.md)
- [Testing](docs/TESTING.md)
