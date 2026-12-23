"""SMS sending, inbound handling and delivery updates on the platform account.

One SignalWire Space serves every customer; a send is allowed only from a
number the caller owns (or any active number for the legacy master token).
Inbound texts are recorded and forwarded to the owning customer's signed
CRM webhooks as ``sms.received``; delivery status callbacks only update the
stored message.
"""

from __future__ import annotations

from . import signalwire_sms


class SmsService:
    def __init__(self, store, sender=None):
        self.store = store
        # sender(config, to, from_number, body, status_callback) -> payload dict
        self._sender = sender or self._default_sender

    @staticmethod
    def _default_sender(config, to, from_number, body, status_callback):
        return signalwire_sms.send_sms(
            space=config["space"], project_id=config["project_id"],
            api_token=config["api_token"], to=to, from_number=from_number,
            body=body, status_callback=status_callback,
        )

    def _config(self):
        config = self.store.get_sms_config(include_secrets=True)
        if not config.get("enabled"):
            raise RuntimeError("SMS is not enabled")
        if not config.get("space") or not config.get("project_id") or not config.get("api_token"):
            raise RuntimeError("SignalWire SMS credentials are incomplete")
        return config

    def _owned_from_number(self, number, owner_user_id):
        rows = self.store.list_numbers(owner_user_id)
        for row in rows:
            if str(row.get("number")) == number and row.get("active"):
                return row
        return None

    def send(self, *, to, from_number, body, owner_user_id=None, status_callback=None):
        to = signalwire_sms.validate_number(to)
        from_number = signalwire_sms.validate_number(from_number)
        body = signalwire_sms.validate_body(body)
        if not self._owned_from_number(from_number, owner_user_id):
            raise RuntimeError("The From number is not an active number you own")
        if self.store.sms_opted_out(to, owner_user_id):
            raise RuntimeError("This recipient has opted out (STOP)")
        config = self._config()
        payload = self._sender(config, to, from_number, body, status_callback)
        self.store.record_sms_message(
            owner_user_id=owner_user_id, direction="outbound",
            from_number=from_number, to_number=to, body=body,
            status=str(payload.get("status") or "queued"),
            provider_message_id=payload.get("sid"),
        )
        return payload

    def record_inbound(self, *, from_number, to_number, body, provider_message_id=None):
        """Record an inbound text and forward it to the owning customer's webhooks."""
        owner = self.store.get_number_owner(to_number) if self.store else None
        self.store.record_sms_message(
            owner_user_id=owner, direction="inbound",
            from_number=from_number, to_number=to_number, body=body,
            status="received", provider_message_id=provider_message_id,
        )
        payload = {"event": "sms.received", "from": from_number, "to": to_number,
                   "body": body, "message_sid": provider_message_id}
        endpoints = self.store.list_webhooks(include_tokens=True, owner_user_id=owner)
        for endpoint in endpoints:
            subscribed = {item.strip() for item in endpoint["events"].split(",")}
            if endpoint["active"] and ("*" in subscribed or "sms.received" in subscribed):
                try:
                    self.store.enqueue_webhook(endpoint["id"], "sms.received", payload)
                except Exception:
                    pass
        return owner

    def apply_status(self, provider_message_id, status, error_code=None):
        return self.store.update_sms_status(provider_message_id, status, error_code)
