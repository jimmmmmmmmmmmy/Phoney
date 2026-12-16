"""Shared fixtures and fakes for focused native pipeline checks."""

from datetime import datetime, timezone
from types import SimpleNamespace

CALL = "CA" + "a" * 32
STREAM = "MZ" + "b" * 32


def session():
    return SimpleNamespace(
        id="native-session",
        canonical_call_sid=CALL,
        native_conference=True,
        native_owner_muted=False,
        phase="connected",
        to="+12025550101",
        created_at=datetime.now(timezone.utc).isoformat(),
        legs={
            "remote": SimpleNamespace(stream_sid=STREAM, generation=1),
            "owner": SimpleNamespace(stream_sid="MZ" + "c" * 32, generation=1),
        },
    )
