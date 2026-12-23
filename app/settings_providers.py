""" SIP carrier providers. """
from __future__ import annotations

import ipaddress



class SettingsProvidersMixin:
    def list_providers(self):
        with self._connect() as db:
            rows = db.execute(
                "SELECT id,name,server,port,username,transport,codecs,allowed_ips,active FROM sip_providers ORDER BY name"
            ).fetchall()
        return [dict(r) for r in rows]

    def list_provider_details(self):
        with self._connect() as db:
            rows = db.execute(
                "SELECT id,name,server,port,username,password_enc,transport,codecs,allowed_ips,active FROM sip_providers ORDER BY name"
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["password"] = self.decrypt(item.pop("password_enc"))
            result.append(item)
        return result

    def get_provider(self, name: str | None = None):
        with self._connect() as db:
            if name:
                row = db.execute(
                    "SELECT id,name,server,port,username,password_enc,transport,codecs,allowed_ips,active FROM sip_providers WHERE name=? AND active=1",
                    (name,),
                ).fetchone()
            else:
                row = db.execute(
                    "SELECT id,name,server,port,username,password_enc,transport,codecs,allowed_ips,active FROM sip_providers WHERE active=1 ORDER BY id LIMIT 1"
                ).fetchone()
        if not row:
            return None
        item = dict(row)
        item["password"] = self.decrypt(item.pop("password_enc"))
        return item

    def first_active_number_for_provider(self, provider: str) -> str | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT number FROM phone_numbers WHERE provider=? AND active=1 ORDER BY id LIMIT 1", (provider,)
            ).fetchone()
        return row["number"] if row else None

    @staticmethod
    def _validate_allowed_ips(value: str) -> str:
        entries = [item.strip() for item in str(value or "").split(",") if item.strip()]
        if len(entries) > 64:
            raise ValueError("Too many provider IP/CIDR entries")
        normalized = []
        for item in entries:
            try:
                network = ipaddress.ip_network(item, strict=False)
            except ValueError as exc:
                raise ValueError(f"Invalid provider IP/CIDR: {item}") from exc
            normalized.append(str(network))
        return ",".join(dict.fromkeys(normalized))

    def save_provider(self, data):
        name = self._validate_config_value(data.get("name", ""), "provider name", 80)
        server = self._validate_provider_server(data.get("server", ""))
        password = str(data.get("password") or "")
        if any(char in password for char in "\r\n;#"):
            raise ValueError("Invalid provider password")
        transport = str(data.get("transport", "udp")).lower().strip()
        if transport not in {"udp", "tcp"}:
            raise ValueError("Provider transport must be udp or tcp")
        try:
            port = int(data.get("port", 5060))
        except (TypeError, ValueError) as exc:
            raise ValueError("Provider port is invalid") from exc
        if not 1 <= port <= 65535:
            raise ValueError("Provider port is invalid")
        codecs = str(data.get("codecs", "ulaw,alaw")).strip()[:120]
        allowed_ips = self._validate_allowed_ips(data.get("allowed_ips", ""))
        if not allowed_ips:
            raise ValueError("At least one provider IP/CIDR allowlist entry is required for inbound SIP")
        username = self._validate_config_value(data.get("username", ""), "provider username", 120)
        with self._connect() as db:
            existing = db.execute("SELECT password_enc FROM sip_providers WHERE name=?", (name,)).fetchone()
            encrypted = self.encrypt(password) if password else (existing["password_enc"] if existing else "")
            if not encrypted:
                raise ValueError("SIP provider password is required for a new provider")
            db.execute(
                """INSERT INTO sip_providers(name,server,port,username,password_enc,transport,codecs,allowed_ips,active) VALUES(?,?,?,?,?,?,?,?,?)
                ON CONFLICT(name) DO UPDATE SET server=excluded.server,port=excluded.port,username=excluded.username,password_enc=excluded.password_enc,
                transport=excluded.transport,codecs=excluded.codecs,allowed_ips=excluded.allowed_ips,active=excluded.active,updated_at=CURRENT_TIMESTAMP""",
                (
                    name,
                    server,
                    port,
                    username,
                    encrypted,
                    transport,
                    codecs,
                    allowed_ips,
                    int(bool(data.get("active", True))),
                ),
            )
        return name
    def delete_provider(self, provider_id):
        with self._connect() as db:
            provider = db.execute("SELECT name FROM sip_providers WHERE id=?", (int(provider_id),)).fetchone()
            if not provider:
                raise ValueError("Provider not found")
            if db.execute("SELECT 1 FROM phone_numbers WHERE provider=?", (provider["name"],)).fetchone():
                raise ValueError("Cannot delete a provider used by a phone number")
            db.execute("DELETE FROM sip_providers WHERE id=?", (int(provider_id),))
