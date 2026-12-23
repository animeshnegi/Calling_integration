""" Extension CRUD, provisioning, credentials and recording switches. """
from __future__ import annotations

import re
import secrets
import string
import time

from typing import Any

from .admin_helpers import browser_username, device_account_for_extension, extension_digits, extension_key, extension_scope, parse_ice_servers, same_account

class SettingsExtensionsMixin:
    def add_extension_to_number(self, number: str, owner_user_id: int | None = None, data: dict | None = None) -> dict:
        """Add the next extension to a phone number.

        Every number's extensions start at 101 and go on from there, so this is
        what the console's "Add extension" does on a line: the next free number
        on *this* number, provisioned with credentials and a default flow.
        """
        number = str(number or "").strip()
        if not number:
            raise ValueError("Choose the phone number this extension belongs to")
        owner = int(owner_user_id) if owner_user_id is not None else self.get_number_owner(number)
        if owner is None:
            raise ValueError("Only a number assigned to a customer can hold extensions")
        if not self._number_belongs_to(owner, number):
            raise ValueError("Number is not assigned to this customer")
        payload = dict(data or {})
        # The console may name the digits it wants ("104"); a request without
        # them gets the next free one. Either way the pair (number, digits) is
        # what an extension is, so a clash is on this very line.
        wanted = extension_digits(payload.get("extension") or payload.get("digits") or "")
        if wanted and not (wanted.isdigit() and 101 <= int(wanted) <= 999):
            raise ValueError("Extension must be a 3-digit number from 101 to 999")
        if wanted and any(row["digits"] == wanted for row in self.extensions_on_number(owner, number)):
            raise ValueError(f"Extension {wanted} already answers on {number}")
        digits = wanted or self.next_extension_number(owner, number)
        payload.update({"extension": digits, "number": number})
        payload.setdefault("active", True)
        self.save_extension(payload, owner)
        return next(
            row for row in self.list_extensions(owner)
            if row["digits"] == digits and row["number"] == str(number)
        )

    def get_number_owner(self, number: str) -> int | None:
        with self._connect() as db:
            row = db.execute("SELECT owner_user_id FROM phone_numbers WHERE number=?", (str(number),)).fetchone()
        return row["owner_user_id"] if row else None

    def remap_extension_references(self) -> int:
        """Rewrite stored flow and group references from digits to their keys.

        After the migration a reference like "101" can point at several rows, so
        every flow is rewritten to the exact key that the line it belongs to
        answers to. References that resolve to nothing are left alone: a
        validator will report them if that flow is ever saved.
        """
        changed = 0
        for flow in self.list_call_routes():
            owner = flow.get("owner_user_id")
            number = flow.get("phone_number")
            route = flow.get("route") or {}
            rewritten = self._remap_nodes(route.get("nodes") or [], int(owner) if owner is not None else None, number)
            if rewritten:
                self.save_call_route(int(owner), {
                    "phone_number": number, "name": flow.get("name") or "Call flow",
                    "route": route, "active": bool(flow.get("active", True)),
                })
                changed += 1
        for flow in self.list_routing_flows():
            owner = flow.get("owner_user_id")
            route = flow.get("route") or {}
            rewritten = self._remap_nodes(route.get("nodes") or [], int(owner) if owner is not None else None, "")
            if rewritten:
                self.save_routing_flow(
                    int(owner),
                    {"name": flow.get("name") or "Call flow", "route": route, "active": bool(flow.get("active", True))},
                    target_type=flow["target_type"], target=flow["target"],
                )
                changed += 1
        for group in self.list_groups():
            members = list(group.get("members") or [])
            rewritten = [
                self._resolve_reference(member, group.get("owner_user_id"), "") or member for member in members
            ]
            if rewritten != members:
                with self._connect() as db:
                    db.execute(
                        "UPDATE extension_groups SET members=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                        (",".join(str(item) for item in rewritten), group["id"]),
                    )
                changed += 1
        return changed

    def _resolve_reference(self, value: Any, owner: Any, number: str) -> str:
        """One stored extension reference, resolved to a key ("" if unknown)."""
        value = str(value or "").strip()
        if not value:
            return ""
        owner_id = int(owner) if str(owner or "").strip().isdigit() else None
        rows = self.list_extensions(owner_id)
        digits, scope = extension_digits(value), extension_scope(value)
        if scope:
            # A key names one line's extension exactly; anything else is unknown.
            return next((row["key"] for row in rows if row["digits"] == digits and row["number"] == scope), "")
        if any(row["key"] == value for row in rows):
            return value
        if number:
            resolved = self.extension_key_for(number, digits, owner_id)
            if resolved:
                return resolved
        return self.extension_key_for_digits(digits, owner_id)

    def _remap_nodes(self, nodes: list, owner: int | None, number: str) -> bool:
        """Rewrite the extension references inside one flow's nodes, in place."""
        changed = False
        scope = str(number or "").strip()
        for node in nodes:
            if not isinstance(node, dict):
                continue
            if node.get("type") == "extension":
                resolved = self._resolve_reference(node.get("extension"), owner, scope)
                if resolved and resolved != str(node.get("extension")):
                    node["extension"] = resolved
                    changed = True
            elif node.get("type") == "voicemail":
                resolved = self._resolve_reference(node.get("mailbox"), owner, scope)
                if resolved and resolved != str(node.get("mailbox")):
                    node["mailbox"] = resolved
                    changed = True
            elif node.get("type") == "ivr":
                fallback = self._resolve_reference(node.get("fallback"), owner, scope)
                if fallback and fallback != str(node.get("fallback")):
                    node["fallback"] = fallback
                    changed = True
            for value in (node.get("extensions") or []):
                resolved = self._resolve_reference(value, owner, scope)
                if resolved and resolved != str(value):
                    node["extensions"] = [resolved if str(item) == str(value) else item for item in node["extensions"]]
                    changed = True
        return changed

    def _number_belongs_to(self, owner_user_id: int | None, number: str) -> bool:
        """Is this DID one of the account's own numbers?"""
        number = str(number or "").strip()
        if not number:
            return False
        return any(
            str(row["number"]) == number and same_account(row.get("owner_user_id"), owner_user_id)
            for row in self.list_numbers()
        )

    def extension_number_row(self, number: Any):
        """The phone_numbers row this number names, or None (see `same_account`)."""
        text = str(number or "").strip()
        if not text:
            return None
        with self._connect() as db:
            return db.execute(
                "SELECT id,number,owner_user_id,provider,inbound_extension,default_outbound,active "
                "FROM phone_numbers WHERE number=?", (text,)
            ).fetchone()

    def save_extension(self, data, owner_user_id: int | None = None, enforce_owner: bool = False):
        """Create or edit one extension, on one of the account's numbers.

        An extension is identified by the phone number it is on and its digits:
        every line starts its own set at 101, so `104` means the 104 of the line
        the call is on. Creating one therefore validates the (phone number,
        digits) pair. A request that names only the digits is accepted while
        exactly one of the account's extensions carries them - naming several is
        an error that asks for the phone number, never a guess - and a customer
        extension with no line at all is refused, because nothing could dial it.
        """
        requested = str(data.get("extension", "")).strip()
        digits = extension_digits(requested)
        if not digits.isdigit() or not 101 <= int(digits) <= 999:
            raise ValueError("Extension must be a 3-digit number from 101 to 999")
        number_text = extension_scope(requested) or str(data.get("number") or "").strip()
        number_row = None
        if number_text:
            number_row = self.extension_number_row(number_text)
            # The number decides the line; the digits decide the device on it.
            # Both are checked, so `101` on a number that already holds one, or
            # on somebody else's number, never becomes a second identity.
            if number_row is None:
                raise ValueError("Extension must belong to one of this account's numbers")
            if number_row["owner_user_id"] is not None and not same_account(number_row["owner_user_id"], owner_user_id):
                raise ValueError("Extension must belong to one of this account's numbers")
            existing = self.resolve_extension(str(number_row["number"]), digits, owner_user_id)
        else:
            matches = [row for row in self.list_extensions(owner_user_id) if row["digits"] == digits]
            if len(matches) > 1:
                raise ValueError(
                    f"{digits} is on more than one of this account's numbers - "
                    "choose the extension on the number it belongs to"
                )
            existing = matches[0] if matches else None
            if existing is None and owner_user_id is not None:
                # A row with no number of its own is named by its digits alone,
                # so that identity cannot belong to two accounts: the account
                # that holds it is named instead - unless the request is the
                # deliberate move of that very row, which is what `reassign`
                # asks for, in which case it is the row being edited.
                held = next(
                    (row for row in self.list_extensions()
                     if not row["number"] and row["digits"] == digits
                     and not same_account(row.get("owner_user_id"), owner_user_id)),
                    None,
                )
                if held is not None and bool(data.get("reassign")):
                    existing = held
                elif held is not None:
                    raise ValueError(
                        f"Extension {digits} already belongs to {self._account_label(held.get('owner_user_id'))}. "
                        "Choose a free extension number, or name the phone number this device belongs to."
                    )
                # A customer's extension belongs to one of their numbers: three
                # digits are resolved inside the current number, so a row with no
                # line answers nothing. While the account has no numbers at all
                # there is nothing to choose, so the row is created waiting for
                # the first line - saving a number adopts it, and the console
                # shows it as "No number yet". Once the account holds a number,
                # that number has to be named rather than guessed.
                if any(row["number"] for row in self.list_extensions(owner_user_id)):
                    raise ValueError(
                        "Choose the phone number this extension belongs to: "
                        "a three-digit extension is resolved inside the current phone number"
                    )
        extension = str(existing["key"]) if existing is not None else extension_key(digits, number_text)
        password = str(data.get("sip_password") or "")
        if any(char in password for char in "\r\n;#"):
            raise ValueError("Invalid SIP password")
        voicemail_enabled_value = data.get("voicemail_enabled")
        voicemail_pin = str(data.get("voicemail_pin") or "")
        voicemail_email = str(data.get("voicemail_email") or "").strip().lower()
        if voicemail_pin and not re.fullmatch(r"\d{4,10}", voicemail_pin):
            raise ValueError("Voicemail PIN must contain 4 to 10 digits")
        if voicemail_email and (len(voicemail_email) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", voicemail_email)):
            raise ValueError("Voicemail notification email is invalid")
        with self._connect() as db:
            row = db.execute(
                "SELECT id,sip_username,sip_password_enc,voicemail_enabled,voicemail_pin_enc,voicemail_email,"
                "voicemail_email_mode,voicemail_email_auto_since_ms,voicemail_email_resume_since_ms,owner_user_id,phone_number_id "
                "FROM extensions WHERE id=?", (int(existing["id"]),)
            ).fetchone() if existing is not None else None
            if row is not None and "voicemail_email" not in data:
                voicemail_email = row["voicemail_email"]
            if "voicemail_email_mode" in data:
                voicemail_email_mode = str(data["voicemail_email_mode"] or "").strip().lower()
                if voicemail_email_mode not in {"auto", "off"}:
                    raise ValueError("Voicemail email setting must be auto or off")
            elif "voicemail_email" in data:
                # Older clients only had an address field: explicitly clearing
                # it was their way to turn notifications off. Keep that intent.
                voicemail_email_mode = "auto" if voicemail_email else "off"
            else:
                voicemail_email_mode = row["voicemail_email_mode"] if row is not None else "auto"
            created = row is None
            # Who this extension belongs to, and who is being asked to own it. A
            # request that says nothing about the owner keeps the one the row has,
            # so an edit can neither take a line from another account nor orphan
            # one into the platform's dial plan.
            if owner_user_id is not None:
                new_owner = int(owner_user_id)
            elif "owner_user_id" in data:
                new_owner = int(data["owner_user_id"]) if str(data.get("owner_user_id", "")).isdigit() else None
            else:
                new_owner = row["owner_user_id"] if row is not None else None
            if row is not None and enforce_owner and owner_user_id is not None and not same_account(row["owner_user_id"], owner_user_id):
                raise ValueError("Extension belongs to another customer")
            # An extension is never handed to a different account by creating a
            # line on a number; moving a live one is a deliberate act - the
            # console asks for it, editing that very extension and its owner.
            if (
                row is not None and row["owner_user_id"] is not None
                and not same_account(row["owner_user_id"], new_owner)
                and not bool(data.get("reassign"))
            ):
                holder = self._account_label(row["owner_user_id"])
                raise ValueError(
                    f"Extension {digits} already belongs to {holder}. "
                    "Choose a free extension number, or edit that extension to move it."
                )
            target_id = int(number_row["id"]) if number_row is not None else None
            if row is not None and (target_id or row["phone_number_id"]) and target_id != row["phone_number_id"]:
                # Moving an extension to another line must not land on top of an
                # extension that is already there.
                clash = db.execute(
                    "SELECT id FROM extensions WHERE extension=? AND phone_number_id=?",
                    (digits, target_id),
                ).fetchone() if target_id is not None else None
                if clash:
                    raise ValueError(f"Extension {digits} is already on that phone number")
            owner_changed = row is not None and not same_account(row["owner_user_id"], new_owner)
            if owner_changed and voicemail_email == row["voicemail_email"]:
                # A retained address belongs to the former customer, not the new
                # one. An explicitly changed address is a deliberate override.
                voicemail_email = ""
            auto_since_ms = int(row["voicemail_email_auto_since_ms"] or 0) if row is not None else 0
            if voicemail_email_mode == "auto" and not voicemail_email and (
                row is None or row["voicemail_email_mode"] != "auto" or row["voicemail_email"]
                or owner_changed or target_id != row["phone_number_id"]
            ):
                # Enabling the owner fallback must not email a backlog recorded
                # before that choice (or before a reassignment).
                auto_since_ms = int(time.time() * 1000)
            resume_since_ms = int(row["voicemail_email_resume_since_ms"] or 0) if row is not None else 0
            if row is not None and ((row["voicemail_email_mode"] == "off" and voicemail_email_mode == "auto")
                                    or owner_changed or target_id != row["phone_number_id"]):
                # The opt-out period or a former owner's mailbox must never be
                # sent to any recipient, even a deliberately supplied override.
                resume_since_ms = int(time.time() * 1000)
            # Devices authenticate with this name, so it is derived here and never
            # accepted from a caller: the account, the extension and the line it
            # answers on. Editing keeps the identity a registered phone already
            # uses, so no handset has to be reconfigured. It is a technical name -
            # nobody ever dials it.
            username = self.canonical_sip_username(
                digits, row["sip_username"] if row is not None else "", number_text,
                self._account_label(new_owner) if new_owner is not None else "",
            )
            voicemail_enabled = bool(voicemail_enabled_value) if voicemail_enabled_value is not None else bool(row and row["voicemail_enabled"])
            # A new extension provisions its own SIP credentials, so a customer
            # can create an extension and register a device without inventing a
            # password first. An explicit password always wins, and editing
            # without one keeps the existing secret.
            generated = False
            if password:
                encrypted = self.encrypt(password)
            elif row is not None:
                encrypted = row["sip_password_enc"]
            else:
                encrypted = self.encrypt(self.generate_sip_password())
                generated = True
            voicemail_pin_enc = self.encrypt(voicemail_pin) if voicemail_pin else (row["voicemail_pin_enc"] if row is not None else "")
            if voicemail_enabled and not voicemail_pin_enc:
                raise ValueError("Voicemail PIN is required when voicemail is enabled")
            if created:
                db.execute(
                    "INSERT INTO extensions(extension,phone_number_id,display_name,sip_username,sip_password_enc,"
                    "webrtc_enabled,recording_enabled,voicemail_enabled,voicemail_pin_enc,voicemail_email,"
                    "voicemail_email_mode,voicemail_email_auto_since_ms,voicemail_email_resume_since_ms,active,owner_user_id) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        digits, target_id, str(data.get("display_name", "")).strip()[:120], username, encrypted,
                        int(bool(data.get("webrtc_enabled"))), int(bool(data.get("recording_enabled", False))),
                        int(voicemail_enabled), voicemail_pin_enc, voicemail_email, voicemail_email_mode, auto_since_ms,
                        resume_since_ms, int(bool(data.get("active", True))), new_owner,
                    ),
                )
            else:
                db.execute(
                    "UPDATE extensions SET extension=?,phone_number_id=?,display_name=?,sip_username=?,sip_password_enc=?,"
                    "webrtc_enabled=?,recording_enabled=?,voicemail_enabled=?,voicemail_pin_enc=?,voicemail_email=?,"
                    "voicemail_email_mode=?,voicemail_email_auto_since_ms=?,voicemail_email_resume_since_ms=?,active=?,owner_user_id=?,"
                    "updated_at=CURRENT_TIMESTAMP WHERE id=?",
                    (
                        digits, target_id, str(data.get("display_name", "")).strip()[:120], username, encrypted,
                        int(bool(data.get("webrtc_enabled"))), int(bool(data.get("recording_enabled", False))),
                        int(voicemail_enabled), voicemail_pin_enc, voicemail_email, voicemail_email_mode, auto_since_ms,
                        resume_since_ms, int(bool(data.get("active", True))), new_owner, row["id"],
                    ),
                )
        owner = new_owner
        # Every extension gets a working call flow of its own. It is only written
        # when the extension is created, so a flow the customer later edits is
        # never overwritten.
        if created and owner is not None and int(bool(data.get("active", True))):
            self.ensure_extension_flow(int(owner), extension, voicemail=bool(voicemail_enabled))
            self.sync_primary_flows(int(owner), extension)
        return extension

    def primary_extension(self, owner_user_id: int, number: str = "") -> str:
        """The first device of a line, by key: 101 on that number.

        With a number - or without one, in which case the account's main line is
        used - this is that line's lowest active extension, the one
        auto-provisioning created when the number was assigned. The key is
        returned rather than the digits because two lines' 101s have to be told
        apart wherever this is compared.
        """
        scope = str(number or "").strip() or self.primary_number(owner_user_id)
        if not scope:
            return ""
        rows = self.extensions_on_number(owner_user_id, scope)
        keys = sorted(
            (str(row["key"]) for row in rows if row["active"] and row["digits"].isdigit()),
            key=lambda value: int(extension_digits(value) or 0),
        )
        return keys[0] if keys else ""

    def sync_primary_flows(self, owner_user_id: int, extension: str) -> None:
        """A line rings every device on it, so adding one extends the line.

        Only a flow explicitly marked as an automatically managed default can
        grow. A matching shape (one 25-second ring step) is not proof: the user
        may have deliberately selected only one desk. Explicit console saves
        revoke automatic expansion, preserving unchecked destinations.
        """
        owner_user_id, extension = int(owner_user_id), str(extension)
        # Only a line the extension belongs to is rewritten: the number in its
        # key, or the account's main line for a row that is still being placed.
        primary_number = extension_scope(extension) or self.primary_number(owner_user_id)
        if not primary_number:
            return
        devices = self.line_devices(owner_user_id, primary_number)
        if len(devices) < 2 or extension not in devices:
            return
        flow = next((row for row in self.list_call_routes(owner_user_id) if row["phone_number"] == primary_number), None)
        if not flow:
            return
        nodes = (flow.get("route") or {}).get("nodes") or []
        if not self._is_generated_ring(nodes, devices):
            return
        mailbox = ""
        if len(nodes) == 2 and str(nodes[1].get("type")) == "voicemail":
            mailbox = str(nodes[1].get("mailbox") or "")
        self.save_call_route(owner_user_id, {
            "phone_number": primary_number, "name": flow.get("name") or "Main call flow",
            "route": self.default_number_route(devices, voicemail=mailbox), "active": bool(flow.get("active", True)),
        })

    @staticmethod
    def _is_generated_ring(nodes, devices: list[str]) -> bool:
        """Is this flow still the ring-the-devices default the platform wrote?"""
        if not nodes or not isinstance(nodes[0], dict):
            return False
        head = nodes[0]
        # Shape alone cannot distinguish a user's single-desk selection from
        # our initial default. Only explicitly managed defaults may grow.
        if head.get("auto_expand") is not True:
            return False
        if str(head.get("type")) != "ring_group" or head.get("group_id") or not head.get("configured"):
            return False
        if int(head.get("timeout") or 0) != 25:
            return False
        members = {str(value) for value in (head.get("extensions") or [])}
        if not members or not members <= set(devices):
            return False
        if len(nodes) == 1:
            return True
        return len(nodes) == 2 and str(nodes[1].get("type")) == "voicemail"

    def primary_number(self, owner_user_id: int) -> str:
        """The customer's main line.

        The number the account's default-outbound flag marks, else the first of
        its numbers that has extensions on it, else its oldest number - so a
        fresh number with no extensions yet still has a main line.
        """
        owner_user_id = int(owner_user_id)
        numbers = [row for row in self.list_numbers(owner_user_id) if row["active"]]
        # The flagged line first - the account has one main line - then the
        # lowest line that has extensions, then the lowest line at all, so a
        # brand new number still answers for an extension added before it.
        for row in numbers:
            if row["default_outbound"]:
                return str(row["number"])
        for row in numbers:
            if self.extensions_on_number(owner_user_id, row["number"]):
                return str(row["number"])
        return str(numbers[0]["number"]) if numbers else ""

    # The identity a device authenticates with. It is a technical name: a phone
    # signs in with it, nobody ever dials it, and it is unique across the whole
    # platform because two customers - even two numbers of one customer - may
    # both have an extension 101. New usernames carry all three parts
    # (`MERIDIAN_101_13025550001`); a name already minted in an older shape
    # (`KUDGTE_101`) is kept as-is, because renaming it would stop the phone
    # that holds it from registering until somebody reconfigured the handset.
    SIP_USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{4,79}$")

    @classmethod
    def generate_sip_username(cls, extension: str, number: Any = "", label: str = "") -> str:
        """`MERIDIAN_101_13025550001` - the account, the extension, its line."""
        digits = extension_digits(extension) or "101"
        stem = re.sub(r"[^A-Za-z0-9]", "", str(label or "")).upper()[:24]
        if not stem:
            stem = "".join(secrets.choice(string.ascii_uppercase) for _ in range(6))
        parts = [stem, digits, re.sub(r"[^0-9]", "", str(number or ""))]
        return "_".join(part for part in parts if part)

    @classmethod
    def canonical_sip_username(cls, extension: str, current: str = "", number: Any = "", label: str = "") -> str:
        """Keep an identity that already names this extension, mint one otherwise.

        Editing an extension must not silently change the identity a phone logs in
        with, so a canonical value is reused; anything else (a row from before this
        rule, a caller-supplied name) is replaced.
        """
        current = str(current or "")
        digits = extension_digits(extension)
        if cls.SIP_USERNAME_RE.match(current) and re.search(rf"_{re.escape(digits)}(_\d+)?$", current):
            return current
        return cls.generate_sip_username(digits, number, label)

    def normalise_sip_usernames(self, db=None) -> int:
        """Give every extension the canonical SIP identity, once, at startup.

        Linked device accounts inherit the identity of the extension they register
        for, so the two never disagree in the generated Asterisk configuration.
        """
        owned = db is None
        if owned:
            db = self._connect()
        try:
            rows = db.execute(
                "SELECT e.id,e.extension,e.sip_username,n.number AS number,u.username AS owner_name FROM extensions e "
                "LEFT JOIN phone_numbers n ON n.id=e.phone_number_id "
                "LEFT JOIN admin_users u ON u.id=e.owner_user_id"
            ).fetchall()
            changed = 0
            for row in rows:
                username = self.canonical_sip_username(
                    extension_key(row["extension"], row["number"] or ""), row["sip_username"],
                    row["number"] or "", row["owner_name"] or "",
                )
                if username == str(row["sip_username"] or ""):
                    continue
                db.execute("UPDATE extensions SET sip_username=? WHERE id=?", (username, row["id"]))
                # A device account names the key that says which line's extension
                # it signs in as, or the digits a legacy row held while they
                # pinned one line through its own `phone_number`.
                key = extension_key(str(row["extension"]), row["number"] or "")
                db.execute(
                    "UPDATE customer_sip_accounts SET sip_username=?,updated_at=CURRENT_TIMESTAMP "
                    "WHERE extension=? OR (extension=? AND phone_number=?)",
                    (username, key, str(row["extension"]), row["number"] or ""),
                )
                changed += 1
            return changed
        finally:
            if owned:
                db.close()

    # A person reads this off the credential sheet and types it into a phone, so
    # every class is present and the characters that get misread (`0/O`, `1/l/I`)
    # are left out. `;`, `#` and whitespace are never generated either: the
    # generated Asterisk configuration rejects a value containing them.
    SIP_PASSWORD_CLASSES = (
        "ABCDEFGHJKLMNPQRSTUVWXYZ",
        "abcdefghijkmnopqrstuvwxyz",
        "23456789",
        "!@$%^&*()-_=+?",
    )

    @classmethod
    def generate_sip_password(cls, length: int = 16) -> str:
        """A strong secret: upper case, lower case, digits and symbols."""
        length = max(12, int(length))
        secret = [secrets.choice(chars) for chars in cls.SIP_PASSWORD_CLASSES]
        pool = "".join(cls.SIP_PASSWORD_CLASSES)
        secret += [secrets.choice(pool) for _ in range(length - len(secret))]
        secrets.SystemRandom().shuffle(secret)
        return "".join(secret)

    def next_extension_number(self, owner_user_id: int | None = None, number: str = "") -> str:
        """Lowest free three-digit extension on this number, starting at 101.

        Every phone number has its own extension set - 101 is where a line
        starts - so 101 is free again on a number that has none, whatever other
        accounts (or another of this account's numbers) are using. Without a
        number the whole account's set is considered, which is what a caller that
        predates per-number extensions gets: nothing is offered twice.
        """
        scope = str(number or "").strip()
        with self._connect() as db:
            if scope:
                rows = db.execute(
                    "SELECT extension FROM extensions WHERE phone_number_id="
                    "(SELECT id FROM phone_numbers WHERE number=?)",
                    (scope,),
                ).fetchall()
                taken = {extension_digits(row["extension"]) for row in rows}
            else:
                rows = db.execute("SELECT extension,phone_number_id FROM extensions").fetchall()
                taken = {
                    extension_digits(row["extension"]) for row in rows
                    if row["phone_number_id"] in (None, "")
                }
        for candidate in range(101, 1000):
            if str(candidate) not in taken:
                return str(candidate)
        raise ValueError("No free extension numbers remain")

    # The address customers point their devices at, and the base their API and
    # webhook examples are built from: this platform's own server, never the
    # carrier trunk it dials out through. An administrator sets it once, as an IP
    # address or a subdomain.
    SERVICE_HOST_RE = re.compile(
        r"^(?=.{1,253}$)[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
        r"(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
    )

    def service_address(self, fallback_host: str = "") -> dict:
        """Where this deployment answers, and the links built from it.

        Two administrator-set addresses, because they travel different paths:
        `service_host` is the SIP address phones register with (a DNS record
        pointing straight at this server - SIP/UDP cannot go through a web
        proxy), and `service_web_host` is the domain the consoles, API and
        webhook examples are served from (typically behind a reverse proxy,
        e.g. tel.example.com). When only one is set it serves both roles, so
        an existing single-address deployment keeps working unchanged.
        """
        settings = self.get_settings()
        host = str(settings.get("service_host") or "").strip()
        web_host = str(settings.get("service_web_host") or "").strip()
        configured = bool(host)
        web_configured = bool(web_host)
        if not host:
            host = web_host or str(fallback_host or "").strip()
        if not web_host:
            web_host = str(settings.get("service_host") or "").strip() or str(fallback_host or "").strip()
        try:
            port = int(settings.get("service_sip_port") or 5060)
        except (TypeError, ValueError):
            port = 5060
        if not 1 <= port <= 65535:
            port = 5060
        return {
            "host": host,
            "port": port,
            "configured": configured,
            "web_host": web_host,
            "web_configured": web_configured,
            "sip": f"{host}:{port}" if host else "",
            "api_base": f"https://{web_host}" if web_host else "",
        }

    def reveal_extension_credentials(self, extension, owner_user_id: int | None = None, fallback_host: str = ""):
        """The SIP credentials a device registers with, plus where to register.

        A device account linked to the extension overrides the extension's own
        secret in the generated Asterisk config, so the effective credential is
        what gets returned.
        """
        row = self._extension_row(extension)
        if not row or (owner_user_id is not None and not same_account(row["owner_user_id"], owner_user_id)):
            raise ValueError("Extension not found")
        owner = row["owner_user_id"]
        digits, scope = str(row["digits"]), str(row["number"])
        # `numbers` is the line the extension belongs to. A platform-owned
        # extension (no customer) has no line, so it lists the platform-owned
        # DIDs that point at it instead. `answers` is the set of numbers whose
        # incoming calls ring this extension.
        visible = [
            item for item in self.list_numbers(owner)
            if item["active"] and (owner is not None or item.get("owner_user_id") is None)
        ]
        # The line the extension belongs to: it calls out on this number and is
        # reached by its three digits there. This is what the sheet means by
        # "Numbers" - a new extension on a line shows that line at once.
        own_line = [item for item in visible if scope and str(item["number"]) == scope]
        # Numbers whose incoming destination is this extension: a call to the
        # number itself rings it. The link may be the key (`101@+1302...`) or the
        # bare digits of an older deployment; a scoped extension is only answered
        # by its own line.
        answers = [
            item for item in visible
            if extension_digits(item["inbound_extension"]) == digits
            and (not scope or str(item["number"]) == scope)
        ]
        numbers = own_line or answers
        device = device_account_for_extension(row, self.list_sip_accounts(owner, include_password=True))
        # A phone registers with this platform, so the platform's own address is
        # the server that belongs in the sheet. A device account's server and then
        # the carrier's are only used while no address has been set, so an
        # existing deployment keeps answering with what it answered before.
        service = self.service_address(fallback_host)
        provider = None
        if service["host"]:
            server = service["host"]
        elif device:
            server = device["server"]
        else:
            provider = self.get_provider(next((item["provider"] for item in numbers if item["provider"]), None)) or self.get_provider()
            server = (provider or {}).get("server", "")
        sip_username = device["sip_username"] if device else (row["sip_username"] or row["key"])
        return {
            "extension": digits,
            "key": row["key"],
            "id": row["id"],
            "digits": digits,
            "number": scope,
            "mailbox": row["mailbox"],
            "display_name": row["display_name"],
            "active": bool(row["active"]),
            "sip_username": sip_username,
            "sip_password": (device or {}).get("sip_password") or (self.decrypt(row["sip_password_enc"]) if row["sip_password_enc"] else ""),
            # The browser softphone signs in on its own identity - the plain
            # one belongs to desk phones and softphones like Zoiper. The sheet
            # shows both only when the extension answers in the browser, and
            # the Softphone button exists only then.
            "webrtc_enabled": bool(row["webrtc_enabled"]),
            "webrtc_sip_username": browser_username(sip_username) if row["webrtc_enabled"] else "",
            "server": server or "",
            "port": int(service["port"] if service["host"] else ((device or provider or {}).get("port") or 5060)),
            "transport": (device or provider or {}).get("transport") or "udp",
            "registration": "device" if device else "extension",
            # The browser's ICE servers travel with the sign-in, so the
            # softphone gathers candidates the platform's network can reach -
            # blank means the built-in STUN default.
            "ice_servers": parse_ice_servers(self.get_settings().get("ice_servers") or ""),
            "device_label": (device or {}).get("label", ""),
            "numbers": [item["number"] for item in numbers],
            "answers": [item["number"] for item in answers],
            "voicemail_enabled": bool(row["voicemail_enabled"]),
            # Carried along so the sheet can offer the whole "register here" value
            # in one piece, and point at the API base, without a second request.
            "registration_address": f"{server}:{int(service['port'] if service['host'] else ((device or provider or {}).get('port') or 5060))}" if server else "",
            "api_base": service["api_base"],
            "managed_address": service["configured"],
        }

    def set_extension_recording(self, extension: str, enabled: bool):
        """Turn one device's recording switch over, on the exact row it names.

        `extension` is the key (`101@+13025550001`), or the digits while one
        extension of the platform carries them; the row is then updated by its
        primary key, because the digits alone are not unique any more.
        """
        row = self._extension_row(str(extension).strip())
        if not row or not row["active"]:
            raise ValueError("Active extension not found")
        with self._connect() as db:
            db.execute(
                "UPDATE extensions SET recording_enabled=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (int(bool(enabled)), int(row["id"])),
            )

    def _assign_extension_to_number(self, extension_id: int, number: str) -> bool:
        """Put one existing extension on this number, unless the digits are taken."""
        with self._connect() as db:
            target = db.execute("SELECT id FROM phone_numbers WHERE number=?", (str(number),)).fetchone()
            row = db.execute("SELECT extension,phone_number_id FROM extensions WHERE id=?", (int(extension_id),)).fetchone()
            if target is None or row is None:
                return False
            if row["phone_number_id"] == target["id"]:
                return True
            clash = db.execute(
                "SELECT 1 FROM extensions WHERE extension=? AND phone_number_id=?",
                (str(row["extension"]), target["id"]),
            ).fetchone()
            if clash:
                return False
            db.execute(
                "UPDATE extensions SET phone_number_id=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (target["id"], int(extension_id)),
            )
        self.remap_extension_references()
        return True

    def _extension_free_on(self, number_id: int, digits: str) -> bool:
        """Is nothing of this line already answering those digits?"""
        with self._connect() as db:
            row = db.execute(
                "SELECT 1 FROM extensions WHERE extension=? AND phone_number_id=?",
                (str(digits), int(number_id)),
            ).fetchone()
        return row is None

    def _adopt_unassigned_extensions(self, owner_user_id: int | None, number: str) -> int:
        """Put the account's number-less extensions on its first line.

        A row can have no line because it was written before extensions belonged
        to a number, or because an API caller named only the digits. It answers
        nothing while it has none - three-digit dialling is resolved inside the
        current phone number - so the account's first number takes them, which is
        what keeps every device an install already had reachable. A row whose
        digits the line already holds is left alone and reported, never merged.
        """
        if owner_user_id is None:
            return 0
        with self._connect() as db:
            first = db.execute(
                "SELECT id FROM phone_numbers WHERE owner_user_id=? ORDER BY id LIMIT 1", (int(owner_user_id),)
            ).fetchone()
            target = db.execute("SELECT id FROM phone_numbers WHERE number=?", (str(number),)).fetchone()
            if first is None or target is None or int(first["id"]) != int(target["id"]):
                return 0
            taken = {
                extension_digits(row["extension"])
                for row in db.execute("SELECT extension FROM extensions WHERE phone_number_id=?", (target["id"],)).fetchall()
            }
            rows = db.execute(
                "SELECT id,extension FROM extensions WHERE phone_number_id IS NULL AND owner_user_id=? ORDER BY id",
                (int(owner_user_id),),
            ).fetchall()
            moved = 0
            for row in rows:
                digits = extension_digits(row["extension"])
                if not digits.isdigit() or digits in taken:
                    continue
                db.execute(
                    "UPDATE extensions SET phone_number_id=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                    (target["id"], row["id"]),
                )
                taken.add(digits)
                moved += 1
        if moved:
            self.remap_extension_references()
        return moved

    def delete_extension(self, extension, owner_user_id: int | None = None):
        """Remove one extension, and every reference to it.

        Extension numbers repeat across numbers and customers, so what is deleted
        is the exact identity: deleting 101 on one number leaves the 101 on the
        other, and every other customer's 101, untouched. A number that still
        points at the extension has to be re-pointed first, because that link is
        what makes an inbound call ring.
        """
        key = str(extension or "").strip()
        digits, scope = extension_digits(key), extension_scope(key)
        if not scope and digits.isdigit():
            # Digits name one extension while exactly one carries them; where
            # several do, the console sends the number as well.
            row = self._extension_row(digits)
            if row is None:
                raise ValueError("Extension not found")
            key = str(row["key"])
        with self._connect() as db:
            if scope:
                found = db.execute(
                    "SELECT id,owner_user_id FROM extensions WHERE extension=? AND phone_number_id="
                    "(SELECT id FROM phone_numbers WHERE number=?)",
                    (digits, scope),
                ).fetchone()
            else:
                found = db.execute(
                    "SELECT id,owner_user_id FROM extensions WHERE extension=? AND phone_number_id IS NULL",
                    (digits,),
                ).fetchone()
            if found is None or (
                owner_user_id is not None and not same_account(found["owner_user_id"], owner_user_id)
            ):
                raise ValueError("Extension not found")
            pointing = next(
                (
                    row["number"] for row in self.list_numbers()
                    if self._link_is(row["inbound_extension"], key, found["owner_user_id"])
                ),
                None,
            )
            if pointing:
                raise ValueError(f"Cannot delete an extension used by inbound number {pointing}")
            if self.extension_is_a_call_default(key):
                raise ValueError("Cannot delete an extension used as a call default; change Call defaults first")
            db.execute("DELETE FROM extensions WHERE id=?", (found["id"],))
            # A device keyed to the extension keeps its registration but is no
            # longer keyed to a device, and no group or flow points at nothing.
            db.execute(
                "UPDATE customer_sip_accounts SET extension='',updated_at=CURRENT_TIMESTAMP WHERE extension=?",
                (digits,),
            )
            for group in db.execute("SELECT id,members FROM extension_groups").fetchall():
                members = [ext for ext in str(group["members"] or "").split(",") if ext and ext != key]
                if len(members) != len(str(group["members"] or "").split(",")):
                    db.execute(
                        "UPDATE extension_groups SET members=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                        (",".join(members), group["id"]),
                    )
            db.execute("DELETE FROM routing_flows WHERE target_type='extension' AND target=?", (key,))
