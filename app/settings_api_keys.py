""" Scoped API keys for the CRM API. """
from __future__ import annotations

import hashlib
import secrets



class SettingsApiKeysMixin:
    def list_api_keys(self, owner_user_id: int | None = None):
        with self._connect() as db:
            where = " WHERE owner_user_id=?" if owner_user_id is not None else ""
            rows = db.execute(f"SELECT id,name,prefix,scopes,active,last_used_at,created_at,owner_user_id FROM api_keys{where} ORDER BY name", (int(owner_user_id),) if owner_user_id is not None else ()).fetchall()
        return [dict(row) for row in rows]

    def create_api_key(self, name: str, scopes: str = "*", owner_user_id: int | None = None):
        name = self._validate_config_value(name, "API key name", 80)
        allowed = {"*", "calls:read", "calls:write", "recordings:read", "voicemail:read", "voicemail:write", "config:read", "webhooks:manage", "sms:read", "sms:write"}
        items = list(dict.fromkeys(item.strip() for item in str(scopes).split(",") if item.strip()))
        if not items or any(item not in allowed for item in items) or ("*" in items and len(items) != 1):
            raise ValueError("Invalid API key scopes")
        token = "eip_" + secrets.token_urlsafe(32)
        digest = hashlib.sha256(token.encode()).hexdigest()
        with self._connect() as db:
            cursor = db.execute("INSERT INTO api_keys(name,prefix,key_hash,scopes,owner_user_id) VALUES(?,?,?,?,?)", (name, token[:12], digest, ",".join(items), owner_user_id))
        return cursor.lastrowid, token

    def update_api_key(self, key_id: int, data: dict, owner_user_id: int | None = None):
        """Rename a key or narrow its scopes. The secret is a hash and is never
        rewritten: to change what a key can do, this edits the grant, and to stop
        it, the key is revoked."""
        name = self._validate_config_value(str(data.get("name", "")).strip(), "API key name", 80)
        allowed = {"*", "calls:read", "calls:write", "recordings:read", "voicemail:read", "voicemail:write", "config:read", "webhooks:manage", "sms:read", "sms:write"}
        items = list(dict.fromkeys(item.strip() for item in str(data.get("scopes", "*")).split(",") if item.strip()))
        if not items or any(item not in allowed for item in items) or ("*" in items and len(items) != 1):
            raise ValueError("Invalid API key scopes")
        with self._connect() as db:
            where = " WHERE id=?" + (" AND owner_user_id=?" if owner_user_id is not None else "")
            params = (int(key_id), int(owner_user_id)) if owner_user_id is not None else (int(key_id),)
            cursor = db.execute(f"UPDATE api_keys SET name=?,scopes=?{where}", (name, ",".join(items), *params))
            if cursor.rowcount == 0:
                raise ValueError("API key not found")

    def revoke_api_key(self, key_id: int, owner_user_id: int | None = None):
        with self._connect() as db:
            if owner_user_id is None:
                result = db.execute("DELETE FROM api_keys WHERE id=?", (int(key_id),))
            else:
                result = db.execute("DELETE FROM api_keys WHERE id=? AND owner_user_id=?", (int(key_id), int(owner_user_id)))
            if result.rowcount == 0:
                raise ValueError("API key not found")

    def authenticate_api_key(self, token: str, required_scope: str | None = None):
        if not token.startswith("eip_") or len(token) > 128:
            return None
        digest = hashlib.sha256(token.encode()).hexdigest()
        with self._connect() as db:
            row = db.execute("SELECT id,name,scopes,owner_user_id FROM api_keys WHERE key_hash=? AND active=1", (digest,)).fetchone()
            if not row:
                return None
            scopes = set(row["scopes"].split(","))
            if required_scope and "*" not in scopes and required_scope not in scopes:
                return False
            db.execute("UPDATE api_keys SET last_used_at=CURRENT_TIMESTAMP WHERE id=?", (row["id"],))
        return {"id": row["id"], "name": row["name"], "scopes": list(scopes), "owner_user_id": row["owner_user_id"]}
