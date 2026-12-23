"""SignalWire SMS: config, send path, inbound webhook and status callbacks."""
from pathlib import Path

import pytest

from app import create_app
from app.config import Config
from app import signalwire_sms
from app.sms_service import SmsService


def sms_client(tmp_path: Path):
    ready = tmp_path / "ari.ready"
    ready.touch()

    class TestingConfig(Config):
        FLASK_ENV = "testing"
        SECRET_KEY = "test-secret-key-which-is-long-enough"
        TELEPHONY_TOKEN = "test-token"
        ASTERISK_ARI_URL = "http://asterisk:8088/ari"
        ASTERISK_ARI_USER = "test-user"
        ASTERISK_ARI_PASSWORD = "test-password"
        ASTERISK_AMI_PASSWORD = "test-password"
        ASTERISK_EXTENSIONS = ("101", "102")
        DEFAULT_EXTENSION = "101"
        SETTINGS_DB_PATH = str(tmp_path / "settings.db")
        CALLS_DB_PATH = str(tmp_path / "calls.db")
        ARI_READY_PATH = str(ready)
        VOICEMAIL_PATH = str(tmp_path / "voicemail")
        VOICEMAIL_CONTEXT = "engineerip"
        ASTERISK_DYNAMIC_CONFIG_PATH = str(tmp_path / "pjsip.dynamic.conf")
        ADMIN_USERNAME = "admin"
        ADMIN_PASSWORD = "test-admin-password-1234"

    app = create_app(TestingConfig)
    store = app.extensions["settings_store"]
    store.save_extension({"extension": "101", "sip_username": "101", "sip_password": "secret101"})
    store.save_number({"number": "+15551230001", "name": "Office"})
    return app, app.test_client(), store


def _enable_sms(store, **overrides):
    data = {"space": "acme.signalwire.com", "project_id": "proj-1",
            "api_token": "token-123", "signing_key": "signing-123", "enabled": True}
    data.update(overrides)
    store.save_sms_config(data)
    return store.get_sms_config(include_secrets=True)


def _signed(params, url, key="signing-123"):
    import base64, hashlib, hmac
    data = url
    for k in sorted(params):
        data += f"{k}{params[k]}"
    return base64.b64encode(hmac.new(key.encode(), data.encode(), hashlib.sha1).digest()).decode()


def test_sms_config_roundtrip_keeps_secrets_encrypted(tmp_path):
    _, _, store = sms_client(tmp_path)
    _enable_sms(store)
    public = store.get_sms_config()
    assert public["enabled"] is True
    assert public["has_api_token"] and public["has_signing_key"]
    assert "api_token" not in public and "signing_key" not in public
    secrets = store.get_sms_config(include_secrets=True)
    assert secrets["api_token"] == "token-123" and secrets["signing_key"] == "signing-123"
    # Blank re-save preserves the ciphertext.
    store.save_sms_config({"space": "acme.signalwire.com", "project_id": "proj-1", "enabled": True})
    assert store.get_sms_config(include_secrets=True)["api_token"] == "token-123"


def test_sms_config_requires_secrets_to_enable(tmp_path):
    _, _, store = sms_client(tmp_path)
    with pytest.raises(ValueError, match="required to enable"):
        store.save_sms_config({"space": "acme.signalwire.com", "project_id": "p", "enabled": True})


def test_send_sms_records_and_requires_owned_number(tmp_path):
    _, _, store = sms_client(tmp_path)
    _enable_sms(store)
    service = SmsService(store, sender=lambda cfg, to, frm, body, cb: {
        "sid": "SM123", "status": "queued", "to": to, "from": frm})
    payload = service.send(to="+15559998888", from_number="+15551230001",
                           body="Hello", owner_user_id=None)
    assert payload["sid"] == "SM123"
    rows = store.list_sms_messages()
    assert rows[0]["status"] == "queued" and rows[0]["provider_message_id"] == "SM123"
    with pytest.raises(RuntimeError, match="not an active number"):
        service.send(to="+15559998888", from_number="+15550000000", body="Hello", owner_user_id=None)


def test_send_sms_rejects_opted_out_recipient(tmp_path):
    _, _, store = sms_client(tmp_path)
    _enable_sms(store)
    store.record_sms_message(owner_user_id=None, direction="inbound",
                              from_number="+15559998888", to_number="+15551230001", body="STOP")
    service = SmsService(store, sender=lambda *a, **k: {"sid": "SM1", "status": "queued"})
    with pytest.raises(RuntimeError, match="opted out"):
        service.send(to="+15559998888", from_number="+15551230001", body="Hello", owner_user_id=None)


def test_api_sms_send_and_list_with_token(tmp_path, monkeypatch):
    app, client, store = sms_client(tmp_path)
    _enable_sms(store)
    service = app.extensions["telephony_service"].sms_service
    monkeypatch.setattr(service, "_sender",
                        lambda cfg, to, frm, body, cb: {"sid": "SM9", "status": "queued", "to": to, "from": frm})
    headers = {"Authorization": "Bearer test-token"}
    assert client.post("/api/v1/sms/send", json={
        "to": "+15559998888", "from": "+15551230001", "body": "Hi"}, headers=headers).status_code == 201
    listing = client.get("/api/v1/sms/messages", headers=headers).get_json()
    assert listing["messages"][0]["provider_message_id"] == "SM9"
    assert client.post("/api/v1/sms/send", json={
        "to": "5559988888", "from": "+15551230001", "body": "Hi"}, headers=headers).status_code == 400
    assert client.get("/api/v1/sms/messages").status_code == 401


def test_sms_scopes_are_accepted(tmp_path):
    _, _, store = sms_client(tmp_path)
    key_id, token = store.create_api_key("sms-key", "sms:read,sms:write")
    identity = store.authenticate_api_key(token, "sms:write")
    assert identity and sorted(identity["scopes"]) == ["sms:read", "sms:write"]


def test_inbound_webhook_records_and_forwards(tmp_path):
    _, client, store = sms_client(tmp_path)
    _enable_sms(store)
    store.save_webhook({"name": "CRM", "url": "https://crm.example/hook", "events": "sms.received", "secret": "shh"})
    params = {"From": "+15559998888", "To": "+15551230001", "Body": "Hello there", "MessageSid": "SMIN1"}
    url = "http://localhost/api/v1/webhooks/signalwire/sms"
    response = client.post(url, data=params, headers={"X-SignalWire-Signature": _signed(params, url)})
    assert response.status_code == 200 and "<Response/>" in response.text
    rows = store.list_sms_messages()
    assert rows[0]["direction"] == "inbound" and rows[0]["status"] == "received"
    pending = store.pending_webhook_deliveries()
    assert any(d["event"] == "sms.received" for d in pending)


def test_inbound_webhook_rejects_bad_signature(tmp_path):
    _, client, store = sms_client(tmp_path)
    _enable_sms(store)
    params = {"From": "+15559998888", "To": "+15551230001", "Body": "Hello"}
    url = "http://localhost/api/v1/webhooks/signalwire/sms"
    assert client.post(url, data=params, headers={"X-SignalWire-Signature": "bogus"}).status_code == 403
    assert store.list_sms_messages() == []


def test_status_callback_updates_and_is_idempotent(tmp_path):
    _, client, store = sms_client(tmp_path)
    _enable_sms(store)
    store.record_sms_message(owner_user_id=None, direction="outbound",
                             from_number="+15551230001", to_number="+15559998888",
                             body="Hi", provider_message_id="SM5")
    params = {"MessageSid": "SM5", "MessageStatus": "delivered"}
    url = "http://localhost/api/v1/webhooks/signalwire/sms-status"
    for _ in range(2):
        assert client.post(url, data=params, headers={"X-SignalWire-Signature": _signed(params, url)}).status_code == 200
    assert store.list_sms_messages()[0]["status"] == "delivered"
    assert client.post(url, data=params, headers={"X-SignalWire-Signature": "bogus"}).status_code == 403


def test_signalwire_send_builds_compatibility_request(tmp_path, monkeypatch):
    calls = {}

    class FakeResponse:
        status_code = 201

        def json(self):
            return {"sid": "SM42", "status": "queued"}

    def fake_post(url, data=None, auth=None, timeout=None):
        calls.update(url=url, data=data, auth=auth)
        return FakeResponse()

    monkeypatch.setattr(signalwire_sms.requests, "post", fake_post)
    payload = signalwire_sms.send_sms(space="acme.signalwire.com", project_id="proj-1",
                                      api_token="tok", to="+15559998888",
                                      from_number="+15551230001", body="Hi",
                                      status_callback="https://api.example/status")
    assert payload["sid"] == "SM42"
    assert calls["url"] == "https://acme.signalwire.com/api/laml/2010-04-01/Accounts/proj-1/Messages"
    assert calls["auth"] == ("proj-1", "tok")
    assert calls["data"]["StatusCallback"] == "https://api.example/status"
    assert signalwire_sms.validate_signature("k", _signed({"a": "1"}, "http://x", "k"), "http://x", {"a": "1"})
