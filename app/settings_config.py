""" Platform settings, per-customer call defaults and secret encryption. """
from __future__ import annotations

import base64
import hashlib
import json

from typing import Any

from .admin_helpers import extension_digits, extension_mailbox, parse_ice_servers

class SettingsConfigMixin:
    def recording_platform_enabled(self) -> bool:
        """The administrator's recording switch.

        False means nothing records anywhere, whatever a customer set on their
        own extension; True lets each device follow its own switch. An
        unset/unknown value reads as off, which is the privacy default every
        install starts from.
        """
        value = str(self.get_settings().get("recording_enabled", "")).strip().lower()
        return value in {"true", "1", "yes", "on"}

    def get_settings(self):
        with self._connect() as db:
            rows = db.execute("SELECT `key`,value FROM settings ORDER BY `key`").fetchall()
        return {r["key"]: r["value"] for r in rows}

    def set_settings(self, values):
        allowed = {
            "recording_enabled",
            "recording_format",
            "recording_retention_days",
            "recording_announcement",
            "recording_announcement_media",
            "recording_beep",
            "recording_max_duration_seconds",
            "default_extension",
            "inbound_fallback_extension",
            "webrtc_enabled",
            "service_host",
            "service_web_host",
            "service_sip_port",
            "sip_auth_digest",
            "ice_servers",
        }
        for key, value in values.items():
            if key not in allowed:
                continue
            text = str(value)
            if len(text) > (4000 if key == "ice_servers" else 2000):
                raise ValueError("Setting is too long")
            if key == "ice_servers":
                # Blank is the built-in STUN default; anything else must be a
                # browser RTCIceServer list or the softphone would be handed
                # config its RTCPeerConnection rejects at call time.
                parse_ice_servers(text)
            if key == "recording_format" and text not in {"wav", "wav49", "gsm", "sln16", "slin16"}:
                raise ValueError("Unsupported recording format")
            if key in {"recording_enabled", "recording_announcement", "recording_beep", "webrtc_enabled"} and text.lower() not in {"true", "false", "1", "0", "yes", "no", "on", "off"}:
                raise ValueError(f"Invalid value for {key}")
            if key in {"recording_retention_days", "recording_max_duration_seconds"}:
                try:
                    number = int(text)
                except ValueError as exc:
                    raise ValueError(f"Invalid value for {key}") from exc
                if key == "recording_retention_days" and not 1 <= number <= 3650:
                    raise ValueError("Recording retention must be between 1 and 3650 days")
                if key == "recording_max_duration_seconds" and not 0 <= number <= 86400:
                    raise ValueError("Maximum recording duration must be between 0 and 86400 seconds")
            if key in {"service_host", "service_web_host"}:
                # An address a device registers with (or the web/API domain):
                # no scheme, no path, no port - the SIP port has its own
                # setting, and a typo here breaks every phone at once.
                text = text.strip()
                if text and not self.SERVICE_HOST_RE.match(text):
                    raise ValueError("Service address must be a hostname or an IP address, without a scheme, path or port")
            if key == "sip_auth_digest" and text.strip().lower() not in {"md5", "sha256", "both"}:
                raise ValueError("SIP digest must be md5, sha256 or both")
            if key == "service_sip_port":
                try:
                    port = int(text)
                except ValueError as exc:
                    raise ValueError("Invalid SIP port") from exc
                if not 1 <= port <= 65535:
                    raise ValueError("SIP port must be between 1 and 65535")
            if key in {"default_extension", "inbound_fallback_extension"}:
                if not text.isdigit() or not 101 <= int(text) <= 999:
                    raise ValueError(f"Invalid extension for {key}")
                with self._connect() as db:
                    if not db.execute("SELECT 1 FROM extensions WHERE extension=? AND active=1", (text,)).fetchone():
                        raise ValueError(f"{key.replace('_', ' ').title()} must be an active extension")
        with self._connect() as db:
            for key, value in values.items():
                if key not in allowed:
                    continue
                # A switch is a switch: store the canonical text, however the
                # caller spelled the boolean, so a reader comparing the stored
                # value and the generated configuration always sees the same one.
                text = str(value)
                if key in {"recording_enabled", "recording_announcement", "recording_beep", "webrtc_enabled"}:
                    text = "true" if text.strip().lower() in {"true", "1", "yes", "on"} else "false"
                if key in {"service_host", "service_web_host"}:
                    text = text.strip()
                if key == "ice_servers":
                    text = json.dumps(parse_ice_servers(text)) if text.strip() else ""
                db.execute(
                    "INSERT INTO settings(`key`,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=CURRENT_TIMESTAMP",
                    (str(key), text),
                )

    # ------------------------------------------------ per-customer call defaults
    # Where a customer's calls go when nothing more specific is chosen: which
    # extension an API request without one uses, and where a DID that has no
    # valid destination lands. Both are the customer's own decision, and both are
    # per customer because an extension belongs to exactly one customer - a
    # single platform-wide value could only ever be right for one of them.
    CALL_DEFAULTS_KEY = "call_defaults"

    def customer_call_defaults(self, owner_user_id: int) -> dict:
        """The stored choice, or the customer's first active device as a default."""
        owner_user_id = int(owner_user_id)
        try:
            stored = json.loads(self.get_settings().get(self.CALL_DEFAULTS_KEY) or "{}")
        except (TypeError, ValueError):
            stored = {}
        entry = stored.get(str(owner_user_id)) or {}
        active = [row["key"] for row in self.list_extensions(owner_user_id) if row["active"]]

        def pick(value) -> str:
            # Stored as the extension's key; a row written before this change -
            # and an API caller reading the digits off a phone - still answers.
            value = str(value or "").strip()
            if value in active:
                return value
            if value.isdigit():
                key = self.extension_key_for_digits(value, owner_user_id)
                if key in active:
                    return key
            return active[0] if active else ""

        return {"outbound": pick(entry.get("outbound")), "fallback": pick(entry.get("fallback"))}

    def set_customer_call_defaults(self, owner_user_id: int, outbound: str, fallback: str) -> dict:
        owner_user_id = int(owner_user_id)
        owned = {row["key"] for row in self.list_extensions(owner_user_id) if row["active"]}
        resolved = {}
        for field, label, value in (
            ("outbound", "Default outbound extension", outbound),
            ("fallback", "Inbound fallback extension", fallback),
        ):
            value = str(value or "").strip()
            if value and value not in owned:
                # The three digits name the account's extension with them; two
                # lines that both hold 101 have to be named by their key.
                key = self.extension_key_for_digits(value, owner_user_id) if value.isdigit() else ""
                if key not in owned:
                    if value.isdigit() and any(row["digits"] == value for row in self.list_extensions(owner_user_id) if row["active"]):
                        raise ValueError(
                            f"{label}: {value} is on more than one of your numbers - choose the extension on the number it belongs to"
                        )
                    raise ValueError(f"{label} must be one of your active extensions")
                value = key
            resolved[field] = value
        with self._connect() as db:
            row = db.execute("SELECT value FROM settings WHERE `key`=?", (self.CALL_DEFAULTS_KEY,)).fetchone()
        try:
            stored = json.loads(row["value"]) if row else {}
        except (TypeError, ValueError):
            stored = {}
        if not isinstance(stored, dict):
            stored = {}
        stored[str(owner_user_id)] = {"outbound": resolved["outbound"], "fallback": resolved["fallback"]}
        # Written directly rather than through set_settings: this is one JSON
        # document for every customer, and it is not an administrative setting.
        with self._connect() as db:
            db.execute(
                "INSERT INTO settings(`key`,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=CURRENT_TIMESTAMP",
                (self.CALL_DEFAULTS_KEY, json.dumps(stored, sort_keys=True)),
            )
        return self.customer_call_defaults(owner_user_id)

    def call_default_for(self, field: str, owner_user_id: int | None) -> str:
        """The effective default, falling back to the legacy platform-wide value."""
        if owner_user_id is not None:
            value = self.customer_call_defaults(int(owner_user_id)).get(field, "")
            if value:
                return value
        legacy = str(self.get_settings().get("default_extension" if field == "outbound" else "inbound_fallback_extension", "")).strip()
        if legacy:
            # A platform-wide last resort from before customers owned this
            # decision. It only counts for the platform's own line: a three-digit
            # number is resolved inside the current phone number, so it is never
            # borrowed by a customer's call.
            row = next(
                (item for item in self.list_extensions() if item["digits"] == extension_digits(legacy) and item["active"]),
                None,
            )
            if row is not None and not row["number"] and row.get("owner_user_id") in (None, ""):
                return str(row["key"])
        return ""

    def adopt_legacy_mailboxes(self, voicemail_store) -> int:
        """Give every migrating extension the voicemail it already had.

        An install that predates number-scoped extensions filed `101` under the
        folder `101`. That row now answers on a phone number and files under
        `101-13025550001`, so the messages are moved across once, at startup,
        rather than left where nothing reads them. The move happens only while
        the digits name exactly one row and no row keeps the bare digits as a
        mailbox of its own - a platform device keeps `900` - and when two lines
        could both mean the same folder nothing is moved at all, because a
        customer's messages must never be merged into the wrong box.
        """
        grouped: dict[str, list[dict]] = {}
        for row in self.list_extensions():
            grouped.setdefault(extension_digits(str(row["key"])), []).append(row)
        moved = 0
        for digits, group in grouped.items():
            if not digits.isdigit() or any(str(row["key"]) == digits for row in group):
                continue
            scoped = [row for row in group if str(row["number"] or "").strip()]
            if len(scoped) != 1:
                continue
            moved += int(voicemail_store.adopt_mailbox(digits, extension_mailbox(str(scoped[0]["key"]))))
        return moved

    def _digits_are_numberless(self, digits: Any) -> bool:
        """Do these digits name a row that has no phone number of its own?

        Those are the platform's own devices. A legacy default written as `101`
        can only mean one of them: an extension that answers inside a phone
        number is never reached by its digits alone, so a bare `101` must not
        hold a line's `101` in place while that line is being taken down.
        """
        text = extension_digits(digits)
        if not text:
            return False
        with self._connect() as db:
            # `phone_number_id IS NULL`, not a join that also reads true for a
            # pointer whose number was just deleted: that is the ambiguity this
            # guard exists to rule out, not a device without a line.
            row = db.execute(
                "SELECT 1 FROM extensions WHERE extension=? AND phone_number_id IS NULL LIMIT 1",
                (text,),
            ).fetchone()
        return row is not None

    def extension_is_a_call_default(self, extension: str) -> bool:
        """Is any customer relying on this extension as their outbound or fallback?

        What is compared is the exact key - the identity every reference uses
        now. Bare digits only count while they are the whole identity of a row
        with no number of its own (a platform device), because inside a number
        the digits alone never name a device: reading them as one is what used
        to keep a line's `101` alive after the number it answered on was gone.
        """
        extension = str(extension)
        digits = extension_digits(extension)
        # A bare `101` names a device only where nothing else can: on a line the
        # same digits are a different device on every line.
        digits_name_a_numberless_row = self._digits_are_numberless(digits)

        def is_it(value) -> bool:
            text = str(value or "").strip()
            if not text:
                return False
            if text == extension:
                return True
            return digits_name_a_numberless_row and text.isdigit() and text == digits

        try:
            stored = json.loads(self.get_settings().get(self.CALL_DEFAULTS_KEY) or "{}")
        except (TypeError, ValueError):
            stored = {}
        if any(is_it(entry.get(field)) for entry in stored.values() if isinstance(entry, dict) for field in ("outbound", "fallback")):
            return True
        with self._connect() as db:
            rows = db.execute(
                "SELECT value FROM settings WHERE `key` IN ('default_extension','inbound_fallback_extension')"
            ).fetchall()
        return any(is_it(row["value"]) for row in rows)

    def decrypt(self, ciphertext):
        from cryptography.fernet import Fernet
        key = base64.urlsafe_b64encode(hashlib.sha256(self.secret_key).digest())
        return Fernet(key).decrypt(ciphertext.encode()).decode()

    def encrypt(self, plaintext):
        from cryptography.fernet import Fernet
        key = base64.urlsafe_b64encode(hashlib.sha256(self.secret_key).digest())
        return Fernet(key).encrypt(plaintext.encode()).decode()
