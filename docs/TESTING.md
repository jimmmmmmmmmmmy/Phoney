# Focused test suite

Run the complete suite:

```sh
.venv/bin/python -m pytest -q
```

The suite contains **151 collected cases**. The Telnyx extension adds dedicated
checks for carrier authentication, routing, native 16 kHz media, browser capture,
voicemail, reconnects, and local release selection. The deployment supervisor
runs the same complete suite, including the voice delivery and call quality
checks added on October 1. The latest integrated run passed 148 cases in
14.9 seconds; the three isolated PostgreSQL cases skipped.


| Area | Cases | Behaviors checked |
| --- | ---: | --- |
| Calling and live evidence | 34 | Browser and phone call setup, signed session binding, hangup races, AI takeover and release, automatic detection handoff, caller barge-in, transcription and noise endpoint recovery, recordings, paced bot output, detection recovery, and voicemail. |
| Browser and dashboard | 27 | Real HTTP asset loading and CSP, actual vendored SDK export, media setup and cancellation, codec status, keypad controls, disconnect cleanup, authenticated quality reporting and its final flush, authentication loss, playback, network recovery, and CRM edits. |
| Auth, storage, setup, and deployment | 34 | PIN lockout and recovery, session expiry, hashed credentials, signed HTTP/WebSocket callbacks, workspace persistence and isolation, private bounded quality diagnostics, JWT grants, Twilio App configuration, deployment draining, rollback, and commit health. |
| Saved call products | 10 | History and exports after restart, pagination, stereo playback, recording headers, detailed/brief summaries and retries, voicemail recording callbacks, and shared notifications. |
| Telnyx and carrier selection | 43 | Signed Call Control events, replay and completion correlation, carrier selection, exact local releases, L16 16 kHz browser/phone relay and synthesis, keypad controls, stream authentication, recording fallback, and prompt carrier cleanup. |
| Vocal delivery | 3 | Real local dialogue WebSocket protocol, complete phrase boundaries across streamed deltas, legacy reply continuity, prefetch across task/playback boundaries, caller interruption cleanup, and delivery-aware cached speech. |

## Test structure

`tests/test_*.py` contains the scenarios. `tests/support/` contains only the
reachable fixtures, provider fakes, and browser harnesses those scenarios need.
Support modules contain no hidden test functions or collection filters. The
retained scenarios and fake behavior were preserved during extraction.

The asset check fetches every script URL from the actual dashboard response. The
CSP check inspects the policy returned by the HTTP route. Both fail when the SDK
route or required Twilio connection permission is removed. Node harnesses cover
UI behavior and SDK integration; they do not validate physical iPhone playback,
browser autoplay, carrier quality, or provider accuracy.

## Database checks

Three cases require `PHONEY_TEST_DATABASE_URL` to point at an isolated PostgreSQL
test database. Without it, those cases skip explicitly. The suite does not use
the installed production database as a substitute.

## Keep the suite small

Keep the suite focused on distinct product behavior and observed regressions.
The original 96-case baseline remains covered; additional cases exercise the
new Telnyx carrier and its media/security boundaries. Replace obsolete or
redundant checks as the implementation evolves. Do not conceal unrelated input
matrices inside loops or exclude a second test archive from normal collection.

The October 1 call-quality repair is a documented exception: it retains the
99 existing cases and adds nine distinct endpoint, playback, browser telemetry,
and authentication/storage scenarios. The full run passed 105 cases in 13.5
seconds, with the three isolated PostgreSQL cases skipped. Future routine
changes should consolidate redundant coverage rather than extend this exception.

This is deliberately narrower coverage than the previous 2,687-case suite.
Repeated implementation assertions and broad input matrices were removed; some
unique edge-case checks were also removed to meet the requested limit. The full
previous suite remains recoverable in Git at commit `67c0bd4`.
