"""Account setup remains read-only by default and reusable after partial failure."""

import base64
import copy
import json

import httpx
import pytest

from scripts.configure_telnyx import APPLICATION_NAME, ConfigurationError, configure


NUMBER = "+15555550123"
NUMBER_ID = "1000000000000000001"
PROFILE_ID = "1000000000000000002"
APP_ID = "3061229999999999999"


@pytest.fixture
def account():
    state = {
        "number": {"id": NUMBER_ID, "phone_number": NUMBER, "status": "active",
                   "connection_id": "", "hd_voice_enabled": False},
        "profile": {"id": PROFILE_ID, "name": "Default", "enabled": True,
                    "whitelisted_destinations": ["US", "CA"]},
        "applications": [], "mutations": [], "fail_attach": False,
    }

    def respond(request):
        path = request.url.path.removeprefix("/v2")
        if request.method != "GET":
            body = json.loads(request.content)
            state["mutations"].append((request.method, path, body))
            if path == "/call_control_applications" and request.method == "POST":
                app = {**body, "id": APP_ID, "record_type": "call_control_application"}
                if state.get("create_inbound_defaults"):
                    app["inbound"] = {"channel_limit": None, "sip_subdomain": None,
                        "shaken_stir_enabled": False, **app.get("inbound", {})}
                state["applications"].append(app)
                return httpx.Response(201, json={"data": copy.deepcopy(app)})
            if path == f"/call_control_applications/{APP_ID}" and request.method == "PATCH":
                applied = copy.deepcopy(body)
                if state.get("ignore_codecs"):
                    applied.pop("inbound", None)
                state["applications"][0].update(applied)
                return httpx.Response(200, json={"data": copy.deepcopy(state["applications"][0])})
            if path == f"/phone_numbers/{NUMBER_ID}" and request.method == "PATCH":
                if state["fail_attach"]:
                    return httpx.Response(500, json={"secret": "must never be echoed"})
                state["number"].update(body)
                return httpx.Response(200, json={"data": copy.deepcopy(state["number"])})
        else:
            resources = {
                "/phone_numbers": [state["number"]],
                f"/phone_numbers/{NUMBER_ID}": state["number"],
                "/outbound_voice_profiles": [state["profile"]],
                f"/outbound_voice_profiles/{PROFILE_ID}": state["profile"],
                "/call_control_applications": state["applications"],
                "/public_key": {"public": base64.b64encode(bytes(range(32))).decode()},
            }
            if state["applications"]:
                resources[f"/call_control_applications/{APP_ID}"] = state["applications"][0]
            if path in resources:
                return httpx.Response(200, json={"data": copy.deepcopy(resources[path])})
        raise AssertionError(f"Unexpected request {request.method} {path}")

    with httpx.Client(base_url="https://api.telnyx.com/v2", transport=httpx.MockTransport(respond)) as client:
        yield state, client


def invoke(client, **options):
    return configure(client, number=NUMBER, public_base_url="https://phoney.dev", **options)


def test_inspection_does_not_mutate_or_save_keys(account):
    state, client = account
    saved = []
    result = invoke(client, persist_environment=saved.append)
    assert result["application_action"] == "create"
    assert not result["applied"]
    assert not state["mutations"] and not saved
    assert "public" not in result and "api_key" not in result


def test_apply_creates_once_and_verifies_hd_number_without_altering_permissions(account, tmp_path):
    state, client = account
    saved = []
    profile_before = copy.deepcopy(state["profile"])
    backup = tmp_path / "telnyx-before.json"
    result = invoke(client, apply=True, persist_environment=saved.append, backup_path=backup)
    assert result["application_action"] == "create"
    assert result["number_attached"] and result["webhook_matches"] and result["hd_voice_enabled"]
    assert saved[0]["TELNYX_CONNECTION_ID"] == APP_ID
    assert saved[0]["TELNYX_PUBLIC_KEY"]
    assert state["profile"] == profile_before
    assert backup.stat().st_mode & 0o777 == 0o600
    original_backup = backup.read_bytes()
    original_mutations = list(state["mutations"])
    invoke(client, apply=True, connection_id=APP_ID, backup_path=backup)
    assert state["mutations"] == original_mutations
    assert backup.read_bytes() == original_backup


def test_partial_failure_saves_application_id_before_number_attach_and_reuses_app(account):
    state, client = account
    state["fail_attach"] = True
    saved = []
    with pytest.raises(ConfigurationError, match="HTTP 500") as caught:
        invoke(client, apply=True, persist_environment=saved.append)
    assert "secret" not in str(caught.value)
    assert saved[0]["TELNYX_CONNECTION_ID"] == APP_ID
    state["fail_attach"] = False
    result = invoke(client, apply=True, connection_id=saved[0]["TELNYX_CONNECTION_ID"])
    assert result["number_attached"]
    assert len([m for m in state["mutations"] if m[0] == "POST"]) == 1


def test_existing_foreign_route_blocks_mutation(account):
    state, client = account
    state["number"]["connection_id"] = "12345"
    with pytest.raises(ConfigurationError, match="another connection"):
        invoke(client, apply=True)
    assert not state["mutations"]


def test_existing_application_channel_limits_survive_webhook_update(account):
    state, client = account
    state["applications"].append({"id": APP_ID, "application_name": APPLICATION_NAME,
        "webhook_event_url": "https://old.example/events",
        "outbound": {"outbound_voice_profile_id": PROFILE_ID, "channel_limit": 2},
        "inbound": {"channel_limit": 3, "sip_subdomain": "existing",
                    "codecs": ["G722", "G711A", "G711U", "VP8", "H.264"]}})
    invoke(client, apply=True)
    assert state["applications"][0]["outbound"]["channel_limit"] == 2
    assert state["applications"][0]["inbound"] == {
        "channel_limit": 3, "sip_subdomain": "existing",
        "codecs": ["OPUS", "AMR-WB", "G722", "G711U", "G711A", "VP8", "H.264"]}
    assert not any(method == "POST" for method, _, _ in state["mutations"])


def test_missing_wideband_codecs_are_repaired_even_when_webhook_and_number_match(account):
    state, client = account
    invoke(client, apply=True)
    state["mutations"].clear()
    state["applications"][0]["inbound"]["codecs"] = ["G722", "G711U", "G711A"]
    result = invoke(client)
    assert not result["hd_codecs_enabled"] and not state["mutations"]
    result = invoke(client, apply=True)
    assert result["hd_codecs_enabled"]
    assert result["application_codecs"][:3] == ["OPUS", "AMR-WB", "G722"]
    assert len(state["mutations"]) == 1
    assert state["mutations"][0][1] == f"/call_control_applications/{APP_ID}"


def test_successful_http_update_without_saved_hd_codecs_is_not_reported_as_configured(account):
    state, client = account
    invoke(client, apply=True)
    state["applications"][0]["inbound"]["codecs"] = ["G711U", "G711A"]
    state["ignore_codecs"] = True
    with pytest.raises(ConfigurationError, match="read-back"):
        invoke(client, apply=True)


def test_creation_with_provider_inbound_defaults_verifies_and_remains_idempotent(account):
    state, client = account
    state["create_inbound_defaults"] = True
    result = invoke(client, apply=True)
    assert result["hd_codecs_enabled"] and result["webhook_matches"]
    assert state["applications"][0]["inbound"]["channel_limit"] is None
    before = list(state["mutations"])
    invoke(client, apply=True)
    assert state["mutations"] == before
