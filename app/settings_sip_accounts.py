""" Customer SIP device accounts. """
from __future__ import annotations


from .admin_helpers import device_account_for_extension, extension_digits, extension_scope, same_account

class SettingsSipAccountsMixin:
    def list_sip_accounts(self, owner_user_id: int | None = None, include_password: bool = False):
        with self._connect() as db:
            where = " WHERE owner_user_id=?" if owner_user_id is not None else ""
            rows = db.execute(f"SELECT id,owner_user_id,label,sip_username,sip_password_enc,server,port,transport,phone_number,extension,registration_status,last_registered_at,active,created_at,updated_at FROM customer_sip_accounts{where}", (int(owner_user_id),) if owner_user_id is not None else ()).fetchall()
        # Extensions first, grouped by the number they belong to and in dialling
        # order; a device that is not keyed to one keeps its place at the end.
        rows = sorted(rows, key=lambda row: (
            0 if extension_digits(row["extension"]) else 1,
            str(row["extension"]),
            int(extension_digits(row["extension"]) or 0),
            str(row["label"]),
        ))
        result = []
        for row in rows:
            item = dict(row); encrypted = item.pop("sip_password_enc")
            item["has_password"] = bool(encrypted)
            if include_password:
                item["sip_password"] = self.decrypt(encrypted)
            result.append(item)
        return result

    def save_sip_account(self, data, owner_user_id: int):
        owner_user_id = int(owner_user_id)
        extension = str(data.get("extension", "")).strip()
        # A device authenticates with this name, so the platform keeps it unique
        # and anchored. Linked to an extension it *is* that extension's generated
        # identity - the customer may not rename the identity their phone logs in
        # with - and no account may take a name an extension already answers to.
        extensions = self.list_extensions()
        digits = extension_digits(extension)
        if extension:
            # A device keyed to an extension *is* that extension's generated
            # identity, and the key is what the row stores so two lines' 101s
            # never look like the same device.
            row = next((item for item in extensions if item["key"] == extension), None)
            wanted_number = str(data.get("phone_number") or "").strip()
            if row is None and extension.isdigit() and not extension_scope(extension):
                # The console may name the digits a person reads. The line the
                # device is being put on answers first, and only a single
                # remaining candidate is unambiguous: two 101s have to be named
                # with their number.
                candidates = [item for item in extensions if item["digits"] == digits]
                if wanted_number:
                    named = [item for item in candidates if item["number"] == wanted_number]
                    candidates = named or candidates
                row = candidates[0] if len(candidates) == 1 else None
            if not row:
                raise ValueError("SIP extension is not assigned to this customer")
            extension = str(row["key"])
            username = str(row["sip_username"] or "") or self.generate_sip_username(
                digits, row["number"], self._account_label(row.get("owner_user_id"))
            )
        else:
            username = self._validate_config_value(data.get("sip_username"), "SIP username", 100)
            # A name an extension answers to is never handed to a device: a
            # three-digit username would collide with the PJSIP endpoint name the
            # extension's own phones are reached by.
            taken = {str(row["sip_username"]) for row in extensions}
            if username in taken or username.isdigit():
                raise ValueError("That SIP username belongs to an extension")
        account_id = int(data["id"]) if str(data.get("id", "")).isdigit() else None
        if any(str(row["sip_username"]) == username and row["id"] != account_id for row in self.list_sip_accounts()):
            raise ValueError("That SIP username is already in use")
        label = self._validate_config_value(data.get("label") or username, "SIP label", 120)
        server = self._validate_provider_server(data.get("server"))
        password = str(data.get("sip_password") or "")
        phone_number = str(data.get("phone_number", "")).strip()
        transport = str(data.get("transport", "udp")).lower()
        port = int(data.get("port", 5060))
        if transport not in {"udp", "tcp", "tls"}:
            raise ValueError("SIP transport must be UDP, TCP, or TLS")
        if not 1 <= port <= 65535:
            raise ValueError("SIP port must be between 1 and 65535")
        if phone_number and not any(row["number"] == phone_number for row in self.list_numbers(owner_user_id)):
            raise ValueError("SIP phone number is not assigned to this customer")
        if extension:
            # The device is keyed to one extension, named by its key or - while
            # only one carries them - by the digits it is dialled with.
            digits, scope = extension_digits(extension), extension_scope(extension)
            match = next(
                (row for row in self.list_extensions(owner_user_id)
                 if row["digits"] == digits and (not scope or row["number"] == scope)),
                None,
            )
            if match is None:
                raise ValueError("SIP extension is not assigned to this customer")
            extension = str(match["key"])
        if extension and phone_number:
            # A device is a phone on one line, so the number it belongs to and
            # the extension it answers have to be the same line.
            scope = extension_scope(extension)
            if scope and scope != phone_number:
                raise ValueError("SIP number and extension belong to different numbers")
            if not scope:
                linked = next((row for row in self.list_numbers(owner_user_id) if str(row["inbound_extension"] or "") == digits), None)
                phone_number = phone_number or ((linked or {}).get("number") or "")
        with self._connect() as db:
            existing = db.execute("SELECT owner_user_id,sip_password_enc FROM customer_sip_accounts WHERE id=?", (account_id,)).fetchone() if account_id else None
            if existing and existing["owner_user_id"] != owner_user_id:
                raise ValueError("SIP account belongs to another customer")
            encrypted = self.encrypt(password) if password else (existing["sip_password_enc"] if existing else "")
            if not encrypted:
                raise ValueError("SIP password is required")
            values = (label, username, encrypted, server, port, transport, phone_number, extension, int(bool(data.get("active", True))))
            if existing:
                db.execute("UPDATE customer_sip_accounts SET label=?,sip_username=?,sip_password_enc=?,server=?,port=?,transport=?,phone_number=?,extension=?,active=?,updated_at=CURRENT_TIMESTAMP WHERE id=?", (*values, account_id))
                return account_id
            return db.execute("INSERT INTO customer_sip_accounts(label,sip_username,sip_password_enc,server,port,transport,phone_number,extension,active,owner_user_id) VALUES(?,?,?,?,?,?,?,?,?,?)", (*values, owner_user_id)).lastrowid

    def set_extension_password(self, extension, password: str = "", owner_user_id: int | None = None) -> dict:
        """Rotate the secret a device registers with.

        A linked device account overrides the extension's own password in the
        generated Asterisk configuration, so the effective credential is what
        changes - otherwise the console would show a new password while the phone
        kept registering with the old one. An empty password generates one.
        """
        row = self._extension_row(str(extension).strip())
        if not row or (owner_user_id is not None and not same_account(row["owner_user_id"], owner_user_id)):
            raise ValueError("Extension not found")
        extension = str(row["key"])
        if password and any(char in password for char in "\r\n;#"):
            raise ValueError("Invalid SIP password")
        secret = password or self.generate_sip_password()
        owner = row["owner_user_id"]
        device = (
            device_account_for_extension(row, self.list_sip_accounts(owner, include_password=True))
            if owner is not None else None
        )
        if device:
            number = str(device.get("phone_number") or "")
            if number and not any(item["number"] == number for item in self.list_numbers(owner)):
                number = ""
            with self._connect() as db:
                db.execute(
                    "UPDATE customer_sip_accounts SET sip_password_enc=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                    (self.encrypt(secret), device["id"]),
                )
            source = "device"
        else:
            with self._connect() as db:
                db.execute(
                    "UPDATE extensions SET sip_password_enc=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                    (self.encrypt(secret), int(row["id"])),
                )
            source = "extension"
        return {"password": secret, "source": source, "owner_user_id": owner}

    def delete_sip_account(self, account_id: int):
        with self._connect() as db:
            cursor = db.execute("DELETE FROM customer_sip_accounts WHERE id=?", (int(account_id),))
            if cursor.rowcount == 0:
                raise ValueError("SIP account not found")
            db.commit()
