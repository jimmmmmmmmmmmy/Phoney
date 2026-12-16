# Testing

Install the dev dependencies and run pytest:

```sh
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
```

The deployment supervisor (`scripts/deploy.py`) runs `pytest -q tests` before activating a new release.

## What is tested

Test files live in `tests/test_*.py` and shared fixtures and fakes live in `tests/support/`. The suite uses mocked Twilio clients, signed synthetic webhooks, and temporary local storage, so running it does not place real phone calls or contact external services.

Coverage includes Twilio call and conference flows, voicemail callbacks, Twilio-native transcription, WAV capture and playback, browser calling tokens and dashboard assets, workspace storage and PIN access, post-call summaries, and deployment draining and rollback.

## PostgreSQL tests

The tests in `tests/test_postgres_storage.py` need `PHONEY_TEST_DATABASE_URL` pointing to a disposable local PostgreSQL database, or they are skipped. They never use `DATABASE_URL`.

```sh
PHONEY_TEST_DATABASE_URL=postgresql://phoney@127.0.0.1:5432/phoney_test .venv/bin/python -m pytest -q
```

## Manual checks

Automated tests mock Twilio and do not check live webhook reachability, carrier audio quality, caller ID display, or browser microphone behavior. Place a real test call after changing telephony or tunnel settings.
