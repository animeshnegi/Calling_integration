""" SignalWire SMS configuration and message history. """

from __future__ import annotations

import re


class SettingsSmsMixin:
    def get_sms_config(self, include_secrets: bool = False):
        """Platform SMS configuration. Secrets are returned only on request.

        One SignalWire Space serves the whole platform (as voicemail email
        does); each customer sends from their own owned number.
        """
        from cryptography.fernet import InvalidToken

        with self._connect() as db:
            row = db.execute(
                "SELECT space,project_id,api_token_enc,signing_key_enc,enabled,updated_at FROM sms_config WHERE id=1"
            ).fetchone()
        result = {"space": "", "project_id": "", "enabled": False,
                  "has_api_token": False, "has_signing_key": False}
        if row:
            result.update({"space": row["space"], "project_id": row["project_id"],
                           "enabled": bool(row["enabled"]),
                           "has_api_token": bool(row["api_token_enc"]),
                           "has_signing_key": bool(row["signing_key_enc"]),
                           "updated_at": row["updated_at"]})
            if include_secrets:
                for field, encrypted in (("api_token", row["api_token_enc"]),
                                          ("signing_key", row["signing_key_enc"])):
                    try:
                        result[field] = self.decrypt(encrypted) if encrypted else ""
                    except InvalidToken:
                        result[field] = ""
                        result[f"{field}_error"] = "Saved SMS credential cannot be decrypted. Restore the original SECRET_KEY or save a replacement."
        return result

    def save_sms_config(self, data):
        if not isinstance(data, dict):
            raise ValueError("SMS configuration must be an object")
        with self._connect() as db:
            row = db.execute(
                "SELECT space,project_id,api_token_enc,signing_key_enc,enabled FROM sms_config WHERE id=1"
            ).fetchone()
            old = dict(row) if row else {}
            # Blank secret fields keep the stored ciphertext (same rule as email).
            space = str(data.get("space", old.get("space", ""))).strip().lower().rstrip("/")
            space = space.removeprefix("https://").removeprefix("http://").rstrip("/")
            if space and (len(space) > 255 or not re.fullmatch(
                    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
                    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*", space)):
                raise ValueError("SignalWire space must be a hostname such as acme.signalwire.com")
            project_id = str(data.get("project_id", old.get("project_id", ""))).strip()
            if len(project_id) > 128 or any(char in project_id for char in " \r\n;"):
                raise ValueError("Project ID is invalid")
            enabled = data.get("enabled", bool(old.get("enabled", False)))
            if not isinstance(enabled, (bool, int)) or enabled not in (0, 1):
                raise ValueError("enabled must be true or false")
            enabled = bool(enabled)
            def secret(name):
                value = str(data.get(name) or "").strip()
                if len(value) > 512 or re.search(r"\s", value):
                    raise ValueError(f"{name.replace('_', ' ').title()} must be pasted without spaces or line breaks")
                return self.encrypt(value) if value else old.get(name + "_enc", "")
            api_token_enc = secret("api_token")
            signing_key_enc = secret("signing_key")
            if enabled and (not space or not project_id or not api_token_enc or not signing_key_enc):
                raise ValueError("Space, project ID, API token and signing key are required to enable SMS")
            db.execute(
                "INSERT INTO sms_config(id,space,project_id,api_token_enc,signing_key_enc,enabled) "
                "VALUES(1,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET space=excluded.space,project_id=excluded.project_id,"
                "api_token_enc=excluded.api_token_enc,signing_key_enc=excluded.signing_key_enc,enabled=excluded.enabled,"
                "updated_at=CURRENT_TIMESTAMP",
                (space, project_id, api_token_enc, signing_key_enc, int(enabled)),
            )

    def record_sms_message(self, *, owner_user_id, direction, from_number, to_number, body,
                           status="queued", provider_message_id=None, error_code=None):
        with self._connect() as db:
            cursor = db.execute(
                "INSERT INTO sms_messages(provider_message_id,owner_user_id,direction,from_number,to_number,body,status,error_code) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (provider_message_id, owner_user_id, direction, str(from_number or ""),
                 str(to_number or ""), str(body or ""), str(status or "queued"), error_code),
            )
        return cursor.lastrowid

    def list_sms_messages(self, owner_user_id=None, limit=50):
        limit = min(200, max(1, int(limit or 50)))
        with self._connect() as db:
            if owner_user_id is None:
                rows = db.execute(
                    "SELECT * FROM sms_messages ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM sms_messages WHERE owner_user_id=? ORDER BY id DESC LIMIT ?",
                    (int(owner_user_id), limit)).fetchall()
        return [dict(row) for row in rows]

    def update_sms_status(self, provider_message_id, status, error_code=None):
        """Apply a SignalWire status callback. Unknown IDs are ignored (200)."""
        if not provider_message_id or not status:
            return False
        with self._connect() as db:
            cursor = db.execute(
                "UPDATE sms_messages SET status=?,error_code=?,updated_at=CURRENT_TIMESTAMP WHERE provider_message_id=?",
                (str(status)[:30], error_code, str(provider_message_id)),
            )
        return cursor.rowcount > 0

    def sms_opted_out(self, number, owner_user_id=None):
        """Has this recipient texted STOP/UNSUBSCRIBE to one of our numbers?

        SignalWire does not manage opt-outs; this is the durable record the
        send path checks before accepting a message.
        """
        with self._connect() as db:
            where = "direction='inbound' AND from_number=? AND UPPER(TRIM(body)) IN ('STOP','STOPALL','UNSUBSCRIBE','CANCEL','QUIT','END','STOP STOP')"
            params = (str(number),)
            if owner_user_id is not None:
                where += " AND owner_user_id=?"
                params += (int(owner_user_id),)
            return db.execute(f"SELECT 1 FROM sms_messages WHERE {where} LIMIT 1", params).fetchone() is not None
