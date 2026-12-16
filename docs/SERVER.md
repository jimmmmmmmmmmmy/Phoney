# Server and deployment

Phoney can run manually with a tunnel helper or as a macOS login service that deploys updates from GitHub.

## Manual run with a tunnel

For local development with real calls, start the app and tunnel together:

```sh
python3 scripts/dev.py start
python3 scripts/dev.py status
python3 scripts/dev.py stop
```

This starts `uvicorn` on `APP_PORT` (default `8000`) and either ngrok or Cloudflare Tunnel depending on `TUNNEL_PROVIDER`. It writes the discovered HTTPS URL to `PUBLIC_BASE_URL` in `.env`. After starting, update your Twilio webhooks with `.venv/bin/python scripts/configure_twilio.py --apply`.

## macOS login service

On macOS, `scripts/server.py` installs a LaunchAgent (`com.newcollege.passive-operator`) that keeps the app, tunnel, and deployment supervisor running while you are logged in.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-lock.txt
python3 scripts/server.py install
```

The installer clones the GitHub repository into `~/Library/Application Support/NewCollegeOperator` with its own `.venv`, `.env`, and `.runtime/` directory. Your working checkout stays untouched, and `.runtime/server-root.json` tells `scripts/server.py` where the installed service lives.

Manage the service from your checkout:

```sh
python3 scripts/server.py status
python3 scripts/server.py start
python3 scripts/server.py stop
python3 scripts/server.py remove
```

After installation, edit `~/Library/Application Support/NewCollegeOperator/.env` to change server settings. Run `stop` and `start` during an idle period to apply `.env` changes. Keep the Mac powered on, online, and logged in; the LaunchAgent uses `caffeinate -i` to block idle sleep, but logging out or shutting down stops the service.

## Automatic deployment

The LaunchAgent runs `scripts/deploy.py run`. It watches `main` via signed `POST /github/webhook` events and polls every 30 seconds as a fallback. Each new commit is built under `.runtime/deploy/releases/<commit>`, tested with `pytest -q tests`, and checked on `APP_PORT + 1` (default `8001`) via `/health`. Before switching the release onto `APP_PORT` (default `8000`), it drains active calls and pending cleanup via `/internal/deploy` for up to 60 seconds, deferring if calls are still active, and rolls back if activation fails.

App code deploys automatically. Changes to `scripts/server.py` or `scripts/deploy.py` require pushing to `main` and rerunning `python3 scripts/server.py install` (existing `.env` and storage files are kept). Inspect deploy state or retry a failed commit from the installed service folder:

```sh
cd "$HOME/Library/Application Support/NewCollegeOperator"
.venv/bin/python scripts/deploy.py status
.venv/bin/python scripts/deploy.py retry
```

## Configuration

Set these values in `.env` (see `.env.example` for all options):

- `APP_PORT`: local app port (default `8000`, range 1024 to 65534). Avoid 4039, 4040, and 4041 so the app and candidate port (`APP_PORT + 1`) do not clash with ngrok (4040) or Cloudflare metrics (4041).
- `TUNNEL_PROVIDER`: `ngrok` (default) or `cloudflare`. With Cloudflare, `TUNNEL_TRANSPORT_PROTOCOL` accepts `auto`, `http2`, or `quic`. Leave `CLOUDFLARE_TUNNEL_CONFIG` and `CLOUDFLARE_PUBLIC_URL` blank for a Quick Tunnel, or set both for a named tunnel.
- `DEPLOY_REPOSITORY`, `GITHUB_WEBHOOK_SECRET` (at least 32 characters), and `DEPLOY_CONTROL_TOKEN` (at least 32 characters, used for `/internal/deploy`). The installer sets `DEPLOY_TRIGGER_PATH` automatically.
- Storage paths: `MEDIA_STORAGE_DIR`, `TRANSCRIPT_STORAGE_DIR`, `VOICEMAIL_STORAGE_DIR`, `CALL_DETAILS_STORAGE_DIR`, and `WORKSPACE_STORAGE_DIR` (or local `DATABASE_URL` for PostgreSQL). Use absolute paths outside release directories so deploys keep saved data. Capture, transcription, and voicemail can each be enabled independently (see [Voicemail](VOICEMAIL.md)).
- `WORKSPACE_ACCESS_ENABLED`: defaults to `false`, leaving the dashboard and read APIs public. To require a 6-digit PIN, configure `WORKSPACE_STORAGE_DIR` or `DATABASE_URL`, run `.venv/bin/python scripts/workspace_access.py set`, and set `WORKSPACE_ACCESS_ENABLED=true`.

## Webhooks, health, and logs

When `PUBLIC_BASE_URL` changes, the supervisor updates Twilio (`/voice`, `/status`) and GitHub (`/github/webhook`) hooks automatically. You can also run the helpers manually from the installed service folder (GitHub hook updates require `gh` logged in with repo admin access):

```sh
.venv/bin/python scripts/configure_twilio.py --apply
.venv/bin/python scripts/configure_github.py --apply
```

Check health and open the dashboard:

```sh
curl http://127.0.0.1:8000/health
.venv/bin/python scripts/open_dashboard.py
```

Logs live under `~/Library/Application Support/NewCollegeOperator/.runtime/`: `server.log` and `server-error.log` (service and supervisor), `deploy/build.log` and `deploy/candidate.log` (builds, tests, and candidate checks), and `app.log` plus `ngrok.log` or `cloudflared.log` (active app and tunnel).
