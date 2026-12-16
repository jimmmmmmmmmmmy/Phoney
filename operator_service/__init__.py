"""Two Twilio call legs joined by a Python audio router or native conference.

* ``sessions`` reserves legs, authenticates stream bindings, and runs deadlines.
* ``audio`` reads both sockets and writes both outputs on a 20 ms clock.
* ``codecs`` frames, decodes, and mixes mu-law audio without ``audioop``.
* ``controls`` parses the owner keypad for IVR digits and shortcuts.
* ``routes`` owns the authenticated API, the TwiML, and the Twilio REST calls.
"""

from .audio import CallRouter
from .controls import Command, Keypad, Profile, load_profiles
from .routes import OperatorController, TwilioLegs, leg_twiml, register_operator_routes
from .sessions import (AGENT, CONNECTED, ENDED, HUMAN, OWNER, REMOTE,
                       OperatorRejected, OperatorSession, OperatorSessions, SessionLeg)

__all__ = [
    "AGENT", "CONNECTED", "CallRouter", "Command", "ENDED", "HUMAN",
    "Keypad", "OWNER", "OperatorController", "OperatorRejected", "OperatorSession",
    "OperatorSessions", "Profile", "REMOTE", "SessionLeg", "TwilioLegs", "leg_twiml",
    "load_profiles", "register_operator_routes",
]
