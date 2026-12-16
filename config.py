"""Load local configuration without exposing credentials in HTTP responses."""

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
SAY_VOICE = re.compile(r"[A-Za-z0-9._-]{1,80}\Z")
LANGUAGE_CODE = re.compile(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8}){0,3}\Z")
LLM_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,99}\Z")


def _parse_bool(name: str, default: str = "false") -> bool:
    raw = os.getenv(name, default).strip().lower()
    if raw not in {"true", "false"}:
        raise ValueError(f"{name} must be true or false.")
    return raw == "true"


def _valid_base_url(value: str, *, allow_path: bool = False) -> bool:
    try:
        url = urlsplit(value)
    except ValueError:
        return False
    if not url.hostname or url.username or url.password or url.query or url.fragment:
        return False
    if not allow_path and url.path:
        return False
    if url.scheme == "https":
        return True
    if url.scheme == "http" and url.hostname in LOCAL_HOSTS:
        return True
    return False


@dataclass(frozen=True)
class Settings:
    account_sid: str
    auth_token: str = field(repr=False)
    public_base_url: str = "http://127.0.0.1:8000"
    github_webhook_secret: str = field(default="", repr=False)
    deploy_repository: str = ""
    deploy_trigger_path: str = ""
    deploy_commit: str = ""
    twilio_number: str = field(default="", repr=False)
    callee_number: str = field(default="", repr=False)
    api_key: str = field(default="", repr=False)
    api_secret: str = field(default="", repr=False)
    twilio_say_voice: str = "Polly.Joanna-Neural"
    twilio_say_language: str = "en-US"
    twilio_transcription_engine: str = "google"
    twilio_transcription_language: str = "en-US"
    greeting_name: str = "Phoney"
    switchboard_setup_timeout: float = 45.0
    deploy_control_token: str = field(default="", repr=False)
    media_capture_enabled: bool = False
    media_storage_dir: str = ""
    media_max_seconds: int = 1800
    transcription_enabled: bool = False
    transcript_storage_dir: str = ""
    voicemail_enabled: bool = False
    voicemail_max_seconds: int = 120
    voicemail_storage_dir: str = ""
    call_details_storage_dir: str = ""
    workspace_storage_dir: str = ""
    database_url: str = field(default="", repr=False)
    workspace_id: str = "default"
    workspace_access_enabled: bool = False
    llm_enabled: bool = False
    llm_provider: str = "openai-compatible"
    llm_api_key: str = field(default="", repr=False)
    llm_base_url: str = "https://api.openai.com/v1"
    llm_model: str = "gpt-4o-mini"
    owner_number: str = field(default="", repr=False)
    allowed_destinations: tuple[str, ...] = ()
    allowed_destination_countries: tuple[str, ...] = ()
    public_calling_enabled: bool = False
    operator_admin_token: str = field(default="", repr=False)
    max_call_seconds: int = 1800
    agent_management_enabled: bool = False
    agent_demo_mode: bool = False
    operator_inbound_enabled: bool = False
    native_conference_enabled: bool = False
    twilio_conference_app_sid: str = ""
    native_conference_jitter_buffer: str = "medium"
    browser_voice_enabled: bool = False
    twilio_browser_app_sid: str = ""

    @property
    def telephony_provider(self) -> str:
        return "twilio"

    def __post_init__(self):
        if type(self.native_conference_enabled) is not bool:
            raise ValueError("NATIVE_CONFERENCE_ENABLED must be true or false.")
        if (not isinstance(self.native_conference_jitter_buffer, str)
                or self.native_conference_jitter_buffer not in {"small", "medium", "large", "off"}):
            raise ValueError("NATIVE_CONFERENCE_JITTER_BUFFER must be small, medium, large, or off.")
        if self.twilio_conference_app_sid and not re.fullmatch(r"AP[0-9a-fA-F]{32}", self.twilio_conference_app_sid):
            raise ValueError("TWILIO_CONFERENCE_APP_SID must be a TwiML application SID.")
        if self.native_conference_enabled and not self.twilio_conference_app_sid:
            raise ValueError("Set TWILIO_CONFERENCE_APP_SID before enabling native conferences.")
        if type(self.browser_voice_enabled) is not bool:
            raise ValueError("BROWSER_VOICE_ENABLED must be true or false.")
        if self.twilio_browser_app_sid and not re.fullmatch(r"AP[0-9a-fA-F]{32}", self.twilio_browser_app_sid):
            raise ValueError("TWILIO_BROWSER_APP_SID must be a TwiML application SID.")
        if self.browser_voice_enabled:
            if not self.api_key or not self.api_secret:
                raise ValueError("Set TWILIO_API_KEY and TWILIO_API_SECRET before enabling browser voice.")
            if not self.twilio_browser_app_sid or not self.twilio_conference_app_sid:
                raise ValueError("Set TWILIO_BROWSER_APP_SID and TWILIO_CONFERENCE_APP_SID before enabling browser voice.")
            if self.twilio_browser_app_sid == self.twilio_conference_app_sid:
                raise ValueError("Browser voice and conference agent require separate TwiML Apps.")
        if not self.account_sid.startswith("AC") or len(self.account_sid) != 34:
            raise ValueError("Set TWILIO_ACCOUNT_SID in .env to your account SID.")
        if not self.auth_token or self.auth_token == "REPLACE_ME":
            raise ValueError("Set TWILIO_AUTH_TOKEN in .env; API secrets cannot validate webhooks.")
        if not _valid_base_url(self.public_base_url, allow_path=False):
            raise ValueError("PUBLIC_BASE_URL must be an HTTPS origin (or localhost HTTP for local dev).")
        if not isinstance(self.twilio_say_voice, str) or not SAY_VOICE.fullmatch(self.twilio_say_voice):
            raise ValueError("TWILIO_SAY_VOICE must be a valid Twilio <Say> voice name.")
        if not isinstance(self.twilio_say_language, str) or not LANGUAGE_CODE.fullmatch(self.twilio_say_language):
            raise ValueError("TWILIO_SAY_LANGUAGE must be a BCP-47 language code such as en-US.")
        if self.twilio_transcription_engine not in {"google", "deepgram"}:
            raise ValueError("TWILIO_TRANSCRIPTION_ENGINE must be google or deepgram.")
        if (not isinstance(self.twilio_transcription_language, str)
                or not LANGUAGE_CODE.fullmatch(self.twilio_transcription_language)):
            raise ValueError("TWILIO_TRANSCRIPTION_LANGUAGE must be a BCP-47 language code such as en-US.")
        if (not isinstance(self.greeting_name, str) or not 1 <= len(self.greeting_name.strip()) <= 80
                or any(ord(c) < 32 for c in self.greeting_name)):
            raise ValueError("GREETING_NAME must be a single-line name of at most 80 characters.")
        if self.deploy_trigger_path and not Path(self.deploy_trigger_path).is_absolute():
            raise ValueError("DEPLOY_TRIGGER_PATH must be an absolute path.")
        for name, number in (("TWILIO_NUMBER", self.twilio_number),
                             ("CALLEE_NUMBER", self.callee_number)):
            if number and not re.fullmatch(r"\+[1-9][0-9]{7,14}", number):
                raise ValueError(f"{name} must be an E.164 phone number including country code.")
        if self.callee_number and not self.twilio_number:
            raise ValueError("Set TWILIO_NUMBER before enabling CALLEE_NUMBER.")
        if self.callee_number and self.callee_number == self.twilio_number:
            raise ValueError("CALLEE_NUMBER must differ from TWILIO_NUMBER.")
        if bool(self.api_key) != bool(self.api_secret):
            raise ValueError("Set TWILIO_API_KEY and TWILIO_API_SECRET together, or neither.")
        if self.api_key and not re.fullmatch(r"SK[0-9a-fA-F]{32}", self.api_key):
            raise ValueError("TWILIO_API_KEY must be an API key SID.")
        if not 1 <= self.switchboard_setup_timeout <= 120:
            raise ValueError("Switchboard setup timeout must be between 1 and 120 seconds.")
        if self.deploy_control_token and len(self.deploy_control_token) < 32:
            raise ValueError("DEPLOY_CONTROL_TOKEN must contain at least 32 characters.")
        if type(self.media_capture_enabled) is not bool:
            raise ValueError("MEDIA_CAPTURE_ENABLED must be true or false.")
        if self.media_capture_enabled and not Path(self.media_storage_dir).is_absolute():
            raise ValueError("Set MEDIA_STORAGE_DIR to an absolute private directory before enabling capture.")
        if type(self.media_max_seconds) is not int or not 1 <= self.media_max_seconds <= 3600:
            raise ValueError("MEDIA_MAX_SECONDS must be between 1 and 3600 seconds.")
        if type(self.transcription_enabled) is not bool:
            raise ValueError("TRANSCRIPTION_ENABLED must be true or false.")
        if self.transcription_enabled and not Path(self.transcript_storage_dir).is_absolute():
            raise ValueError("TRANSCRIPT_STORAGE_DIR must be an absolute private directory.")
        if type(self.voicemail_enabled) is not bool:
            raise ValueError("VOICEMAIL_ENABLED must be true or false.")
        if type(self.voicemail_max_seconds) is not int or not 2 <= self.voicemail_max_seconds <= 600:
            raise ValueError("VOICEMAIL_MAX_SECONDS must be between 2 and 600 seconds.")
        if self.voicemail_enabled and not Path(self.voicemail_storage_dir).is_absolute():
            raise ValueError("VOICEMAIL_STORAGE_DIR must be an absolute private directory.")
        if self.call_details_storage_dir and not Path(self.call_details_storage_dir).is_absolute():
            raise ValueError("CALL_DETAILS_STORAGE_DIR must be an absolute private directory.")
        if self.workspace_storage_dir:
            workspace_path = Path(self.workspace_storage_dir)
            if (not workspace_path.is_absolute() or workspace_path == Path(workspace_path.anchor)
                    or ".." in workspace_path.parts):
                raise ValueError("WORKSPACE_STORAGE_DIR must be an absolute private directory.")
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", self.workspace_id):
            raise ValueError("WORKSPACE_ID must be a lowercase identifier of at most 64 characters.")
        if type(self.workspace_access_enabled) is not bool:
            raise ValueError("WORKSPACE_ACCESS_ENABLED must be true or false.")
        if self.database_url:
            try:
                database = urlsplit(self.database_url)
                if (database.scheme not in {"postgres", "postgresql"}
                        or database.hostname not in {None, "localhost", "127.0.0.1", "::1"}
                        or not database.path.strip("/") or database.fragment):
                    raise ValueError
                database.port
                options = parse_qs(database.query)
                if "service" in options:
                    raise ValueError
                for option in ("host", "hostaddr"):
                    for host in options.get(option, []):
                        if host not in {"localhost", "127.0.0.1", "::1"} and not (
                                option == "host" and host.startswith("/") and "," not in host):
                            raise ValueError
            except ValueError:
                raise ValueError("DATABASE_URL must identify a local PostgreSQL database.") from None
        if self.workspace_access_enabled and not (self.database_url or self.workspace_storage_dir):
            raise ValueError("Set DATABASE_URL or WORKSPACE_STORAGE_DIR before enabling workspace access.")
        if self.call_details_storage_dir:
            details_path = Path(self.call_details_storage_dir).resolve()
            if any(path and Path(path).resolve() == details_path
                   for path in (self.transcript_storage_dir, self.voicemail_storage_dir)):
                raise ValueError("CALL_DETAILS_STORAGE_DIR must differ from transcript and voicemail storage.")
        if type(self.llm_enabled) is not bool:
            raise ValueError("LLM_ENABLED must be true or false.")
        if self.llm_provider != "openai-compatible":
            raise ValueError("LLM_PROVIDER must be openai-compatible.")
        if not _valid_base_url(self.llm_base_url, allow_path=True):
            raise ValueError("LLM_BASE_URL must be an HTTPS URL (or localhost HTTP for local models).")
        if not isinstance(self.llm_model, str) or not LLM_MODEL_ID.fullmatch(self.llm_model):
            raise ValueError("LLM_MODEL must be a valid model identifier.")
        if self.llm_enabled and (not self.llm_api_key or self.llm_api_key == "REPLACE_ME"):
            raise ValueError("Set LLM_API_KEY before enabling LLM_ENABLED.")
        if self.owner_number and not re.fullmatch(r"\+[1-9][0-9]{7,14}", self.owner_number):
            raise ValueError("OWNER_NUMBER must be an E.164 phone number including country code.")
        if len(set(self.allowed_destinations)) != len(self.allowed_destinations):
            raise ValueError("ALLOWED_DESTINATIONS lists the same number more than once.")
        for destination in self.allowed_destinations:
            if not re.fullmatch(r"\+[1-9][0-9]{7,14}", destination):
                raise ValueError("ALLOWED_DESTINATIONS values must be E.164 phone numbers.")
            # Loops are prevented at configuration time, not only per request.
            if destination in {self.owner_number, self.twilio_number}:
                raise ValueError("ALLOWED_DESTINATIONS cannot contain OWNER_NUMBER or TWILIO_NUMBER.")
        if (not isinstance(self.allowed_destination_countries, tuple)
                or any(country != "US" for country in self.allowed_destination_countries)
                or len(set(self.allowed_destination_countries)) != len(self.allowed_destination_countries)):
            raise ValueError("ALLOWED_DESTINATION_COUNTRIES supports US only, listed once, or an empty value.")
        if self.operator_admin_token and len(self.operator_admin_token) < 32:
            raise ValueError("OPERATOR_ADMIN_TOKEN must contain at least 32 characters.")
        if type(self.public_calling_enabled) is not bool:
            raise ValueError("PUBLIC_CALLING_ENABLED must be true or false.")
        if type(self.max_call_seconds) is not int or not 30 <= self.max_call_seconds <= 14400:
            raise ValueError("MAX_CALL_SECONDS must be between 30 and 14400 seconds.")
        if type(self.agent_management_enabled) is not bool:
            raise ValueError("AGENT_MANAGEMENT_ENABLED must be true or false.")
        if type(self.agent_demo_mode) is not bool:
            raise ValueError("AGENT_DEMO_MODE must be true or false.")
        if self.agent_demo_mode and not self.agent_management_enabled:
            raise ValueError("Enable AGENT_MANAGEMENT_ENABLED before AGENT_DEMO_MODE.")
        if type(self.operator_inbound_enabled) is not bool:
            raise ValueError("OPERATOR_INBOUND_ENABLED must be true or false.")
        if self.agent_management_enabled and not (self.workspace_storage_dir or self.database_url):
            raise ValueError("Set WORKSPACE_STORAGE_DIR or DATABASE_URL before enabling agent management.")
        if self.operator_inbound_enabled and not self.operator_ready:
            raise ValueError("Configure the operator bridge before enabling inbound operator routing.")

    @property
    def switchboard_ready(self):
        return bool(self.callee_number and self.twilio_number)

    @property
    def operator_ready(self):
        """Whether an explicitly configured bridge can reserve call sessions."""
        return bool(self.owner_number and self.twilio_number
                    and self.operator_admin_token
                    and (self.allowed_destinations or self.allowed_destination_countries
                         or self.operator_inbound_enabled))

    @classmethod
    def from_env(cls):
        load_dotenv(ROOT / ".env")
        public_base = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")
        if not public_base:
            port = os.getenv("APP_PORT", "8000").strip()
            public_base = f"http://127.0.0.1:{port}"
        return cls(
            account_sid=os.getenv("TWILIO_ACCOUNT_SID", "").strip(),
            auth_token=os.getenv("TWILIO_AUTH_TOKEN", "").strip(),
            public_base_url=public_base,
            github_webhook_secret=os.getenv("GITHUB_WEBHOOK_SECRET", "").strip(),
            deploy_repository=os.getenv("DEPLOY_REPOSITORY", "").strip(),
            deploy_trigger_path=os.getenv("DEPLOY_TRIGGER_PATH", "").strip(),
            deploy_commit=os.getenv("DEPLOY_COMMIT", "").strip(),
            twilio_number=os.getenv("TWILIO_NUMBER", "").strip(),
            callee_number=os.getenv("CALLEE_NUMBER", "").strip(),
            api_key=os.getenv("TWILIO_API_KEY", "").strip(),
            api_secret=os.getenv("TWILIO_API_SECRET", "").strip(),
            twilio_say_voice=os.getenv("TWILIO_SAY_VOICE", "Polly.Joanna-Neural").strip(),
            twilio_say_language=os.getenv("TWILIO_SAY_LANGUAGE", "en-US").strip(),
            twilio_transcription_engine=os.getenv("TWILIO_TRANSCRIPTION_ENGINE", "google").strip().lower(),
            twilio_transcription_language=os.getenv("TWILIO_TRANSCRIPTION_LANGUAGE", "en-US").strip(),
            greeting_name=os.getenv("GREETING_NAME", "Phoney").strip(),
            deploy_control_token=os.getenv("DEPLOY_CONTROL_TOKEN", "").strip(),
            media_capture_enabled=_parse_bool("MEDIA_CAPTURE_ENABLED"),
            media_storage_dir=os.getenv("MEDIA_STORAGE_DIR", "").strip(),
            media_max_seconds=int(os.getenv("MEDIA_MAX_SECONDS", "1800")),
            transcription_enabled=_parse_bool("TRANSCRIPTION_ENABLED"),
            transcript_storage_dir=os.getenv("TRANSCRIPT_STORAGE_DIR", "").strip(),
            voicemail_enabled=_parse_bool("VOICEMAIL_ENABLED"),
            voicemail_max_seconds=int(os.getenv("VOICEMAIL_MAX_SECONDS", "120")),
            voicemail_storage_dir=os.getenv("VOICEMAIL_STORAGE_DIR", "").strip(),
            call_details_storage_dir=os.getenv("CALL_DETAILS_STORAGE_DIR", "").strip(),
            workspace_storage_dir=os.getenv("WORKSPACE_STORAGE_DIR", "").strip(),
            database_url=os.getenv("DATABASE_URL", "").strip(),
            workspace_id=os.getenv("WORKSPACE_ID", "default").strip(),
            workspace_access_enabled=_parse_bool("WORKSPACE_ACCESS_ENABLED"),
            llm_enabled=_parse_bool("LLM_ENABLED"),
            llm_provider=os.getenv("LLM_PROVIDER", "openai-compatible").strip().lower(),
            llm_api_key=os.getenv("LLM_API_KEY", "").strip(),
            llm_base_url=os.getenv("LLM_BASE_URL", "https://api.openai.com/v1").strip().rstrip("/"),
            llm_model=os.getenv("LLM_MODEL", "gpt-4o-mini").strip(),
            owner_number=os.getenv("OWNER_NUMBER", "").strip(),
            allowed_destinations=tuple(
                value.strip() for value in os.getenv("ALLOWED_DESTINATIONS", "").split(",")
                if value.strip()),
            allowed_destination_countries=tuple(
                value.strip().upper() for value in os.getenv("ALLOWED_DESTINATION_COUNTRIES", "").split(",")
                if value.strip()),
            operator_admin_token=os.getenv("OPERATOR_ADMIN_TOKEN", "").strip(),
            public_calling_enabled=_parse_bool("PUBLIC_CALLING_ENABLED"),
            max_call_seconds=int(os.getenv("MAX_CALL_SECONDS", "1800")),
            agent_management_enabled=_parse_bool("AGENT_MANAGEMENT_ENABLED"),
            agent_demo_mode=_parse_bool("AGENT_DEMO_MODE"),
            operator_inbound_enabled=_parse_bool("OPERATOR_INBOUND_ENABLED"),
            native_conference_enabled=_parse_bool("NATIVE_CONFERENCE_ENABLED"),
            twilio_conference_app_sid=os.getenv("TWILIO_CONFERENCE_APP_SID", "").strip(),
            native_conference_jitter_buffer=os.getenv("NATIVE_CONFERENCE_JITTER_BUFFER", "medium").strip().lower(),
            browser_voice_enabled=_parse_bool("BROWSER_VOICE_ENABLED"),
            twilio_browser_app_sid=os.getenv("TWILIO_BROWSER_APP_SID", "").strip(),
        )
