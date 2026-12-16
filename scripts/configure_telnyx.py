"""Inspect or configure Phoney's existing Telnyx number. Never places a call."""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from urllib.parse import urlsplit

import httpx
from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parents[1]
APPLICATION_NAME = "Phoney HD Voice"
API_ORIGIN = "https://api.telnyx.com/v2"
NUMBER_PATTERN = re.compile(r"\+[1-9][0-9]{7,14}\Z")
RESOURCE_PATTERN = re.compile(r"[0-9]{1,25}\Z")
HD_CODECS = ("OPUS", "AMR-WB", "G722")
FALLBACK_CODECS = ("G711U", "G711A")


class ConfigurationError(ValueError):
    pass


def request(client, method: str, path: str, *, payload=None, params=None):
    """Keep API errors useful without echoing provider responses or credentials."""
    response = client.request(method, path, json=payload, params=params)
    if response.status_code >= 400:
        raise ConfigurationError(f"Telnyx {method} {path} failed with HTTP {response.status_code}.")
    try:
        result = response.json()
    except ValueError as exc:
        raise ConfigurationError("Telnyx returned malformed JSON.") from exc
    if not isinstance(result, dict) or "data" not in result:
        raise ConfigurationError("Telnyx returned an unexpected response shape.")
    return result


def resource(client, method, path, *, payload=None):
    data = request(client, method, path, payload=payload)["data"]
    if not isinstance(data, dict):
        raise ConfigurationError("Telnyx returned an unexpected resource.")
    return data


def collection(client, path, *, params=None):
    """Inspect all pages so an existing named application is never missed."""
    found = []
    for page in range(1, 101):
        result = request(client, "GET", path, params={
            **(params or {}), "page[number]": page, "page[size]": 100,
        })
        data = result["data"]
        if not isinstance(data, list) or any(not isinstance(row, dict) for row in data):
            raise ConfigurationError("Telnyx returned an unexpected collection.")
        found.extend(data)
        total_pages = result.get("meta", {}).get("total_pages")
        if not data or (isinstance(total_pages, int) and page >= total_pages) or len(data) < 100:
            return found
    raise ConfigurationError("Telnyx pagination exceeded the inspection limit.")


def private_json(path: Path, payload):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return
    with os.fdopen(descriptor, "w") as stream:
        json.dump(payload, stream, indent=2)
        stream.write("\n")


def save_environment(path: Path, values: dict[str, str]):
    """Atomically preserve unrelated settings and write private Telnyx values."""
    lines = path.read_text().splitlines() if path.exists() else []
    remaining = dict(values)
    updated = []
    for line in lines:
        match = re.match(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z_0-9]*)\s*=", line)
        if match and match.group(1) in values:
            key = match.group(1)
            if key in remaining:
                updated.append(f"{key}='{remaining.pop(key)}'")
        else:
            updated.append(line)
    updated.extend(f"{key}='{value}'" for key, value in remaining.items())
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".telnyx-env-", dir=path.parent)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            stream.write("\n".join(updated) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def configure(client, *, number: str, public_base_url: str, application_name=APPLICATION_NAME,
              connection_id="", outbound_profile_id="", apply=False,
              persist_environment=None, backup_path=None):
    if not NUMBER_PATTERN.fullmatch(number):
        raise ConfigurationError("Set TELNYX_NUMBER to the purchased number in +E.164 format.")
    origin = urlsplit(public_base_url)
    if (origin.scheme != "https" or not origin.hostname or origin.username or origin.password
            or origin.path not in {"", "/"} or origin.query or origin.fragment):
        raise ConfigurationError("PUBLIC_BASE_URL must be an HTTPS origin without a path.")
    for identifier in (connection_id, outbound_profile_id):
        if identifier and not RESOURCE_PATTERN.fullmatch(identifier):
            raise ConfigurationError("Use numeric Telnyx application and outbound profile IDs.")
    webhook_url = public_base_url.rstrip("/") + "/telnyx/events"
    numbers = collection(client, "/phone_numbers", params={"filter[phone_number]": number})
    matches = [row for row in numbers if row.get("phone_number") == number]
    if len(matches) != 1:
        raise ConfigurationError("Expected exactly one purchased Telnyx number in this account.")
    phone = matches[0]
    number_id = str(phone.get("id", ""))
    if not RESOURCE_PATTERN.fullmatch(number_id) or phone.get("status") != "active":
        raise ConfigurationError("The purchased Telnyx number is not active.")
    if outbound_profile_id:
        profile = resource(client, "GET", f"/outbound_voice_profiles/{outbound_profile_id}")
    else:
        profiles = collection(client, "/outbound_voice_profiles")
        defaults = [row for row in profiles if row.get("name") == "Default"]
        if len(defaults) != 1:
            raise ConfigurationError("Set TELNYX_OUTBOUND_VOICE_PROFILE_ID to an existing voice profile.")
        profile = defaults[0]
    profile_id = str(profile.get("id", ""))
    if not RESOURCE_PATTERN.fullmatch(profile_id) or not profile.get("enabled"):
        raise ConfigurationError("The selected Telnyx outbound voice profile is disabled.")
    if connection_id:
        application = resource(client, "GET", f"/call_control_applications/{connection_id}")
    else:
        applications = collection(client, "/call_control_applications")
        matches = [row for row in applications if row.get("application_name") == application_name]
        if len(matches) > 1:
            raise ConfigurationError("Multiple Phoney applications exist; set TELNYX_CONNECTION_ID.")
        application = matches[0] if matches else None
    if application is not None:
        connection_id = str(application.get("id", ""))
        if not RESOURCE_PATTERN.fullmatch(connection_id):
            raise ConfigurationError("Telnyx returned an invalid Call Control application ID.")
    existing_connection = str(phone.get("connection_id") or "")
    if existing_connection and existing_connection != connection_id:
        raise ConfigurationError("This number is already attached to another connection; inspect its routing first.")
    public_key = resource(client, "GET", "/public_key").get("public", "")
    try:
        if not isinstance(public_key, str) or len(base64.b64decode(public_key, validate=True)) != 32:
            raise ConfigurationError("Telnyx returned an invalid Ed25519 public key.")
    except (ValueError, binascii.Error) as exc:
        raise ConfigurationError("Telnyx returned an invalid Ed25519 public key.") from exc
    desired = {
        "application_name": application_name, "active": True,
        "webhook_event_url": webhook_url, "webhook_api_version": "2",
        "anchorsite_override": "Latency", "dtmf_type": "RFC 2833",
        "redact_dtmf_debug_logging": True,
        "outbound": {"outbound_voice_profile_id": profile_id},
    }
    inbound = dict((application or {}).get("inbound") or {})
    existing_codecs = inbound.get("codecs", [])
    if (not isinstance(existing_codecs, list)
            or any(not isinstance(codec, str) for codec in existing_codecs)):
        raise ConfigurationError("Telnyx returned an invalid application codec list.")
    # The live application API exposes the portal's offered-codec setting.
    # Keep all HD options ahead of compatibility codecs and preserve extras.
    preferred = HD_CODECS + FALLBACK_CODECS
    inbound["codecs"] = list(preferred) + [codec for codec in existing_codecs if codec not in preferred]
    desired["inbound"] = inbound
    application_action = "update" if application is not None else "create"
    if apply:
        if backup_path:
            private_json(backup_path, {
                "phone_number_id": number_id, "connection_id": phone.get("connection_id"),
                "hd_voice_enabled": phone.get("hd_voice_enabled"), "application": application,
            })
        if application is None:
            application = resource(client, "POST", "/call_control_applications", payload=desired)
            connection_id = str(application.get("id", ""))
            if not RESOURCE_PATTERN.fullmatch(connection_id):
                raise ConfigurationError("Telnyx created an application without a valid ID.")
        else:
            # Preserve channel limits and unrelated outbound settings on an existing application.
            desired["outbound"] = {**(application.get("outbound") or {}), **desired["outbound"]}
            if not application_matches(application, desired):
                resource(client, "PATCH", f"/call_control_applications/{connection_id}", payload=desired)
        values = {"TELNYX_CONNECTION_ID": connection_id, "TELNYX_NUMBER": number,
                  "TELNYX_PHONE_NUMBER_ID": number_id,
                  "TELNYX_OUTBOUND_VOICE_PROFILE_ID": profile_id, "TELNYX_PUBLIC_KEY": public_key}
        # Persist immediately after app creation so a later failed step can be retried safely.
        if persist_environment:
            persist_environment(values)
        if existing_connection != connection_id or phone.get("hd_voice_enabled") is not True:
            resource(client, "PATCH", f"/phone_numbers/{number_id}", payload={
                "connection_id": connection_id, "hd_voice_enabled": True,
            })
        application = resource(client, "GET", f"/call_control_applications/{connection_id}")
        phone = resource(client, "GET", f"/phone_numbers/{number_id}")
        if (not application_matches(application, desired)
                or str(phone.get("connection_id")) != connection_id
                or phone.get("hd_voice_enabled") is not True):
            raise ConfigurationError("Telnyx read-back did not match the requested application and HD number routing.")
    return {
        "applied": apply, "phone_number": number, "phone_number_id": number_id,
        "application_id": connection_id or None, "application_name": application_name,
        "application_action": application_action,
        "webhook_url": webhook_url, "outbound_voice_profile_id": profile_id,
        "hd_voice_enabled": phone.get("hd_voice_enabled") is True,
        "number_attached": bool(connection_id and str(phone.get("connection_id")) == connection_id),
        "webhook_matches": bool(application and application_matches(application, desired)),
        "application_codecs": ((application or {}).get("inbound") or {}).get("codecs", []),
        "hd_codecs_enabled": bool(application and all(
            codec in (application.get("inbound") or {}).get("codecs", []) for codec in HD_CODECS)),
        "webhook_public_key_available": True,
        "media_codec": "L16", "media_sample_rate": 16000,
    }


def application_matches(application, desired):
    return all(application.get(key) == value for key, value in desired.items()
               if key not in {"inbound", "outbound"}) and all(
        (application.get("inbound") or {}).get(key) == value
        for key, value in desired.get("inbound", {}).items()) and (
        str((application.get("outbound") or {}).get("outbound_voice_profile_id"))
        == desired["outbound"]["outbound_voice_profile_id"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Create/update the app, attach the number and save IDs locally")
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env")
    parser.add_argument("--public-base-url", help="HTTPS service origin; defaults to PUBLIC_BASE_URL")
    parser.add_argument("--application-name", default=APPLICATION_NAME)
    parser.add_argument("--outbound-profile-id", help="Use this existing outbound voice profile")
    args = parser.parse_args()
    load_dotenv(args.env_file, override=True)
    api_key = os.getenv("TELNYX_API_KEY", "").strip()
    if not api_key:
        raise ConfigurationError("Set TELNYX_API_KEY in the private environment file.")
    with httpx.Client(base_url=API_ORIGIN, headers={"Authorization": "Bearer " + api_key},
                      timeout=httpx.Timeout(15, connect=5), follow_redirects=False) as client:
        result = configure(client, number=os.getenv("TELNYX_NUMBER", "").strip(),
            public_base_url=args.public_base_url or os.getenv("PUBLIC_BASE_URL", "").strip(),
            application_name=args.application_name,
            connection_id=os.getenv("TELNYX_CONNECTION_ID", "").strip(),
            outbound_profile_id=args.outbound_profile_id or os.getenv("TELNYX_OUTBOUND_VOICE_PROFILE_ID", "").strip(),
            apply=args.apply, backup_path=ROOT / ".runtime" / "telnyx-before.json",
            persist_environment=lambda values: save_environment(args.env_file, values))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    try:
        main()
    except httpx.HTTPError as exc:
        print(f"Telnyx transport failed ({type(exc).__name__}).", file=sys.stderr)
        sys.exit(1)
    except (ConfigurationError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
