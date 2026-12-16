"""Owner keypad commands and profile helpers.

The parser is pure: one digit plus a monotonic time in, one command out. That
keeps the transport's rule (only the bound owner leg may send keys) separate
from the product rule (``#1``-``#9`` shortcuts, ``#0`` release, ``##`` literal
``#``, and bare digits for remote IVR input).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
import time

from .sessions import HUMAN

MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,99}\Z")
PROFILES_FILE = "profiles.json"
PROFILE_FIELDS = ("name", "system_prompt", "model", "actions", "demo_phrase")
PROFILE_KEYS = tuple(str(key) for key in range(1, 10))
DEFAULT_PROFILE_KEYS = ("1", "2", "3", "4")
RELEASE_KEY = "0"
DEFAULT_PROFILE = "1"
ACTIONS = frozenset({"reply", "digits"})

MAX_PROMPT_CHARS = 2000
MAX_NAME_CHARS = 80
MAX_PHRASE_CHARS = 400

IDLE = "idle"
AFTER_HASH = "after_hash"
PROFILE = "profile"
RELEASE = "release"
HASH = "hash"
DIGITS = "digits"
IGNORED = "ignored"

PREFIX_SECONDS = 2.0
COALESCE_SECONDS = 0.3
MAX_IVR_DIGITS = 32
KEYPAD_KEYS = frozenset("0123456789*#")
IVR_KEYS = frozenset("0123456789*")
REPORTED = frozenset({"invalid-shortcut", "expired-shortcut", "agent-mode-digits"})


@dataclass(frozen=True)
class Command:
    """One decision from the keypad parser, ready for the controller."""

    kind: str
    value: str = ""
    reason: str = ""


@dataclass(frozen=True)
class Profile:
    """One saved instruction set behind ``#1``-``#9``."""

    key: str
    name: str
    system_prompt: str
    demo_phrase: str
    actions: tuple[str, ...] = ("reply",)
    model: str = ""

    def __post_init__(self):
        if self.key not in PROFILE_KEYS:
            raise ValueError("A profile key must be one of #1-#9.")
        for label, value in (("name", self.name), ("system_prompt", self.system_prompt),
                             ("demo_phrase", self.demo_phrase), ("model", self.model)):
            if not isinstance(value, str):
                raise ValueError(f"Profile {self.key} needs text for {label}.")
        if not 1 <= len(self.name.strip()) <= MAX_NAME_CHARS or "\n" in self.name:
            raise ValueError(f"Profile {self.key} needs a one-line name.")
        if not 1 <= len(self.system_prompt.strip()) <= MAX_PROMPT_CHARS:
            raise ValueError(f"Profile {self.key} needs a system prompt within "
                             f"{MAX_PROMPT_CHARS} characters.")
        if not 1 <= len(self.demo_phrase.strip()) <= MAX_PHRASE_CHARS:
            raise ValueError(f"Profile {self.key} needs a one-line demo phrase within "
                             f"{MAX_PHRASE_CHARS} characters.")
        if "\n" in self.demo_phrase or "\r" in self.demo_phrase:
            raise ValueError(f"Profile {self.key} needs a one-line demo phrase.")
        actions = tuple(self.actions)
        if not actions or len(set(actions)) != len(actions):
            raise ValueError(f"Profile {self.key} needs at least one action, without repeats.")
        if any(action not in ACTIONS for action in actions):
            raise ValueError(f"Profile {self.key} may only allow: {', '.join(sorted(ACTIONS))}.")
        if self.model.strip() and not MODEL_ID.fullmatch(self.model.strip()):
            raise ValueError(f"Profile {self.key} must name a valid model identifier, or nothing.")

    @property
    def speaks(self) -> bool:
        return "reply" in self.actions


def load_profiles(path=None) -> dict[str, Profile]:
    """Read the saved profiles; a malformed file is refused, never guessed."""
    source = Path(path) if path is not None else Path(__file__).with_name(PROFILES_FILE)
    try:
        document = json.loads(source.read_text("utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"Profiles file must be readable JSON: {source.name}") from exc
    entries = document.get("profiles") if isinstance(document, dict) else None
    if not isinstance(entries, dict) or set(entries) != set(DEFAULT_PROFILE_KEYS):
        raise ValueError("Profiles file must define exactly #1-#4.")
    profiles = {}
    for key in DEFAULT_PROFILE_KEYS:
        entry = entries[key]
        if not isinstance(entry, dict) or set(entry) != set(PROFILE_FIELDS):
            raise ValueError(f"Profile {key} must define exactly: {', '.join(PROFILE_FIELDS)}.")
        if not isinstance(entry["actions"], list):
            raise ValueError(f"Profile {key} action allowlist must be a list.")
        profiles[key] = Profile(
            key=key, name=entry["name"], system_prompt=entry["system_prompt"],
            demo_phrase=entry["demo_phrase"], actions=tuple(entry["actions"]),
            model=entry["model"],
        )
    return profiles


class Keypad:
    """The two-state owner-keypad parser for one owner leg."""

    def __init__(self, *, prefix_seconds: float = PREFIX_SECONDS,
                 coalesce_seconds: float = COALESCE_SECONDS, clock=time.monotonic):
        for label, value in (("prefix_seconds", prefix_seconds),
                             ("coalesce_seconds", coalesce_seconds)):
            if not isinstance(value, (int, float)) or isinstance(value, bool) or not 0 < value <= 10:
                raise ValueError(f"{label} must be between 0 and 10 seconds.")
        self.prefix_seconds = float(prefix_seconds)
        self.coalesce_seconds = float(coalesce_seconds)
        self.clock = clock
        self.state = IDLE
        self.prefix_at: float | None = None
        self.flush_at: float | None = None
        self._digits = ""

    @property
    def queued_digits(self) -> str:
        return self._digits

    @property
    def pending(self) -> str:
        if self.state == AFTER_HASH:
            return HASH
        return self._digits

    @property
    def due_at(self) -> float | None:
        points = [self.prefix_at]
        if self._digits:
            points.append(self.flush_at)
        pending = [point for point in points if point is not None]
        return min(pending) if pending else None

    def remaining(self, now=None) -> float | None:
        due = self.due_at
        return None if due is None else max(0.0, due - self._now(now))

    def feed(self, digit, *, mode: str = HUMAN, now=None) -> Command:
        if not isinstance(digit, str) or len(digit) != 1 or digit not in KEYPAD_KEYS:
            return Command(IGNORED, reason="not-a-key")
        moment = self._now(now)
        if self.state == AFTER_HASH:
            self.state = IDLE
            self.prefix_at = None
            if digit == RELEASE_KEY:
                return Command(RELEASE, digit)
            if digit in PROFILE_KEYS:
                return Command(PROFILE, digit)
            if digit == "#":
                return Command(HASH, "#")
            return Command(IGNORED, reason="invalid-shortcut")
        if digit == "#":
            self.state = AFTER_HASH
            self.prefix_at = moment + self.prefix_seconds
            return Command(IGNORED, reason="awaiting-suffix")
        if digit in IVR_KEYS:
            if mode != HUMAN:
                return Command(IGNORED, reason="agent-mode-digits")
            self._digits += digit
            if len(self._digits) >= MAX_IVR_DIGITS:
                return self._take()
            self.flush_at = moment + self.coalesce_seconds
            return Command(IGNORED, reason="coalescing")
        return Command(IGNORED, reason="not-a-key")

    def expire(self, now=None) -> Command | None:
        moment = self._now(now)
        if self.state == AFTER_HASH and self.prefix_at is not None and moment >= self.prefix_at:
            self.state = IDLE
            self.prefix_at = None
            return Command(IGNORED, reason="expired-shortcut")
        if self._digits and self.flush_at is not None and moment >= self.flush_at:
            return self._take()
        return None

    def _take(self) -> Command:
        digits, self._digits = self._digits, ""
        self.flush_at = None
        return Command(DIGITS, digits)

    def _now(self, now=None) -> float:
        return self.clock() if now is None else float(now)
