""" Extension identity and resolution (keys, endpoints, mailboxes). """
from __future__ import annotations

import json

from typing import Any

from .admin_helpers import endpoint_name, extension_digits, extension_key, extension_mailbox, extension_scope, same_account

class SettingsExtensionIdentityMixin:
    def _extension_view(self, item: dict) -> dict:
        """A row the rest of the app reads: the digits and the number they are on.

        `extension` is the three digits - what the database stores - and `key` is
        the identity every reference, flow, mailbox and endpoint uses, e.g.
        `101@+13025550001`. An extension with no phone number has no key beyond
        its digits, and nothing dials it: that is the point, not an oversight.
        """
        digits = extension_digits(item.get("extension"))
        number = str(item.get("number") or "").strip()
        item["extension"] = digits
        item["digits"] = digits
        item["number"] = number
        item["key"] = extension_key(digits, number)
        item["mailbox"] = extension_mailbox(item["key"])
        item["endpoint"] = endpoint_name(item["key"])
        return item

    def list_extensions(self, owner_user_id: int | None = None):
        """Every extension row, ordered by the number it belongs to and then its digits.

        The identity is (phone_number_id, extension): two numbers of one customer
        each start their own set at 101, and the digits alone never name a device
        outside the number the call is on.
        """
        with self._connect() as db:
            where = " WHERE e.owner_user_id=?" if owner_user_id is not None else ""
            rows = db.execute(
                "SELECT e.id,e.extension,e.phone_number_id,e.display_name,e.sip_username,e.webrtc_enabled,"
                "e.recording_enabled,e.voicemail_enabled,e.voicemail_email,e.voicemail_email_mode,"
                "e.voicemail_email_auto_since_ms,e.voicemail_email_resume_since_ms,e.active,e.owner_user_id,n.number AS number,"
                "n.owner_user_id AS number_owner_user_id "
                "FROM extensions e LEFT JOIN phone_numbers n ON n.id=e.phone_number_id" + where,
                (int(owner_user_id),) if owner_user_id is not None else (),
            ).fetchall()
        return sorted(
            (self._extension_view(dict(row)) for row in rows),
            key=lambda row: (row["number"], int(row["digits"]) if row["digits"].isdigit() else 0),
        )

    def endpoint_name(self, extension: str) -> str:
        """The globally unique PJSIP identity of one extension.

        Digits plus the line they belong to (`101-13025550001`): two 101s can
        never collide, `PJSIP/101` is never ambiguous, and no name carries the
        `@` a PJSIP section cannot hold. A platform row keeps its digits - it
        answers only in the operator's own context.
        """
        return endpoint_name(extension)

    def extensions_on_number(self, owner_user_id: int | None, number: str, active_only: bool = True) -> list[dict]:
        """The extensions that belong to one phone number: its own set, from 101 up."""
        number = str(number or "").strip()
        return [
            row for row in self.list_extensions(owner_user_id)
            if row["number"] == number and (not active_only or row["active"])
        ]

    def unassigned_extensions(self, owner_user_id: int | None = None, active_only: bool = True) -> list[dict]:
        """Extensions with no phone number.

        They are the platform's own devices (no customer, the operator's context)
        or rows an operator has not put on a line yet. Either way no three-digit
        dial reaches them: an extension answers only on the number it is on.
        """
        return [
            row for row in self.list_extensions(owner_user_id)
            if not row["number"] and (not active_only or row["active"])
        ]

    def _link_is(self, link: Any, key: str, owner_user_id: int | None) -> bool:
        """Does a number's stored inbound link name this extension?"""
        text = str(link or "").strip()
        if not text:
            return False
        if text == str(key):
            return True
        if extension_scope(text):
            return False
        return extension_digits(text) == extension_digits(key)

    def line_devices(self, owner_user_id: int | None, number: str, active_only: bool = True) -> list[str]:
        """The extension keys a line's generated flow rings: its own set, in dialling order."""
        rows = self.extensions_on_number(owner_user_id, number, active_only)
        keys = []
        for row in sorted(rows, key=lambda item: int(item["digits"]) if item["digits"].isdigit() else 0):
            if row["key"] not in keys:
                keys.append(str(row["key"]))
        return keys

    def resolve_extension(self, number: str, digits: Any, owner_user_id: int | None = None):
        """Which extension answers these digits on this number - and only here.

        Three digits always resolve inside the phone number the call is on: `104`
        on +13025550001 is that line's 104. A line that has no 104 has no 104 -
        there is deliberately no fallback to another number, to the account's
        lowest line, to the platform's own rows or to another customer.
        """
        wanted = extension_digits(digits)
        number = str(number or "").strip()
        if not wanted or not number:
            return None
        rows = self.list_extensions(owner_user_id)
        return next((row for row in rows if row["number"] == number and row["digits"] == wanted), None)

    def extension_key_for(self, number: str, digits: Any, owner_user_id: int | None = None) -> str:
        """The key of the extension that answers these digits on this number."""
        row = self.resolve_extension(number, digits, owner_user_id)
        return str(row["key"]) if row else ""

    def call_extension_names(self, owner_user_id: int | None) -> list[str]:
        """Every extension name this account's call records may carry.

        A record names the exact extension - its key, `101@+13025550001` - so two
        101s are never the same row in a history. A record written before that,
        or by a caller that only gave the digits, is this account's while exactly
        one extension on the whole platform answers those digits; that keeps an
        older install's history readable without ever mixing two customers' 101s.
        """
        rows = self.list_extensions(owner_user_id)
        names = [str(row["key"]) for row in rows]
        if owner_user_id is not None and rows:
            seen: dict[str, int] = {}
            for row in self.list_extensions():
                seen[row["digits"]] = seen.get(row["digits"], 0) + 1
            names.extend(row["digits"] for row in rows if seen.get(row["digits"]) == 1)
        return names

    def resolve_requested_extension(self, value: Any, owner_user_id: int | None = None) -> tuple[str, str]:
        """An API request's extension as its key, or the reason it cannot be one.

        A key names one extension exactly. Bare digits name the single row of
        this account that carries them; when several rows carry them the request
        is ambiguous - the caller has to name the phone number - and nothing is
        guessed.
        """
        text = str(value or "").strip()
        if not text:
            return "", "Extension is required"
        if extension_scope(text):
            row = self._extension_row(text)
            if row is None or (
                owner_user_id is not None and not same_account(row.get("owner_user_id"), owner_user_id)
            ):
                return "", "Extension not found"
            return str(row["key"]), ""
        digits = extension_digits(text)
        if not digits.isdigit():
            return "", "Extension not found"
        rows = [row for row in self.list_extensions(owner_user_id) if row["digits"] == digits]
        if not rows:
            return "", "Extension not found"
        # A row with no number of its own is named by its digits - that is its
        # key - so the plain digits are exact here, never a guess.
        if any(str(row["key"]) == digits for row in rows):
            return digits, ""
        if len(rows) > 1:
            return "", (
                f"{digits} is on more than one of this account's numbers - "
                "name the phone number as well"
            )
        return str(rows[0]["key"]), ""

    def extension_key_for_digits(self, digits: Any, owner_user_id: int | None = None) -> str:
        """The key of the one row these digits name, or "" when several do.

        This is the explicit-ambiguity rule: a caller that knows only `101` gets
        an answer while exactly one of the account's extensions carries it, and
        must name the phone number when more than one does - guessing would ring
        the wrong desk.
        """
        wanted = extension_digits(digits)
        if not wanted:
            return ""
        rows = [row for row in self.list_extensions(owner_user_id) if row["digits"] == wanted]
        return str(rows[0]["key"]) if len(rows) == 1 else ""

    def scoped_extension_keys(self, number: str, owner_user_id: int | None, *, include_platform: bool = False) -> list[str]:
        """Every extension an inbound call on this number may reach, by key.

        Exactly one number's own set. Another of the account's numbers is a
        different line with its own set, so its extensions do not answer here;
        the platform's own rows belong to the operator's line and are not part of
        any customer's number either.
        """
        keys = [row["key"] for row in self.extensions_on_number(owner_user_id, number)]
        if include_platform and owner_user_id is not None:
            keys.extend(
                row["key"] for row in self.unassigned_extensions(None)
                if row.get("owner_user_id") in (None, "")
            )
        seen, ordered = set(), []
        for key in keys:
            if key not in seen:
                seen.add(key)
                ordered.append(key)
        return ordered

    def get_call_owner(self, extension: str) -> int | None:
        """Resolve legacy call identities conservatively, without guessing digits."""
        rows = self.list_extensions()
        if extension_scope(extension):
            matches = [row for row in rows if row["key"] == extension]
        else:
            matches = [row for row in rows if row["digits"] == extension]
        return matches[0]["owner_user_id"] if len(matches) == 1 else None

    def get_extension_owner(self, extension: str) -> int | None:
        """The account that holds this extension key.

        The key carries its number, so the answer is exact: one line's 101 can
        belong to a different account than another's without either being
        guessed at. Digits on their own name a row only while exactly one
        extension platform-wide carries them.
        """
        key = str(extension or "").strip()
        digits, scope = extension_digits(key), extension_scope(key)
        if not digits:
            return None
        with self._connect() as db:
            if scope:
                row = db.execute(
                    "SELECT e.owner_user_id FROM extensions e JOIN phone_numbers n ON n.id=e.phone_number_id "
                    "WHERE e.extension=? AND n.number=?",
                    (digits, scope),
                ).fetchone()
                return row["owner_user_id"] if row else None
            plain = db.execute(
                "SELECT owner_user_id FROM extensions WHERE extension=? AND phone_number_id IS NULL",
                (digits,),
            ).fetchone()
            if plain is not None:
                # A row with no line of its own is named by its digits alone:
                # the digits are its key, so the answer is exact.
                return plain["owner_user_id"]
            rows = db.execute("SELECT owner_user_id FROM extensions WHERE extension=?", (digits,)).fetchall()
        owners = {item["owner_user_id"] for item in rows}
        return owners.pop() if len(owners) == 1 else None

    def extension_row(self, extension):
        """One extension row, named by its key or - while one row carries them - by its digits."""
        return self._extension_row(extension)

    def _extension_row(self, extension):
        """One extension row by key (`101@+13025550001`) or, when unique, by digits."""
        key = str(extension or "").strip()
        digits, scope = extension_digits(key), extension_scope(key)
        if not digits:
            return None
        columns = (
            "id,extension,display_name,sip_username,sip_password_enc,owner_user_id,voicemail_enabled,"
            "voicemail_pin_enc,recording_enabled,webrtc_enabled,active,phone_number_id"
        )
        with self._connect() as db:
            if scope:
                rows = db.execute(
                    f"SELECT {columns} FROM extensions WHERE extension=? AND phone_number_id="
                    "(SELECT id FROM phone_numbers WHERE number=?)",
                    (digits, scope),
                ).fetchall()
            else:
                rows = db.execute(
                    f"SELECT {columns} FROM extensions WHERE extension=? AND phone_number_id IS NULL", (digits,)
                ).fetchall()
                if not rows:
                    # Nothing carries the plain digits as its own identity: they
                    # name the single row that answers them, and nothing at all
                    # while several do.
                    rows = db.execute(f"SELECT {columns} FROM extensions WHERE extension=?", (digits,)).fetchall()
            if len(rows) != 1:
                return None
            item = dict(rows[0])
            number = db.execute(
                "SELECT number FROM phone_numbers WHERE id=?", (item["phone_number_id"],)
            ).fetchone() if item["phone_number_id"] else None
            item["number"] = str(number["number"]) if number else ""
        return self._extension_view(item)

    def get_extension_password(self, extension):
        row = self._extension_row(extension)
        return self.decrypt(row["sip_password_enc"]) if row else ""

    def get_voicemail_pin(self, extension):
        row = self._extension_row(extension)
        if row is None:
            row = self._voicemail_aliases().get(str(extension))
        return self.decrypt(row["voicemail_pin_enc"]) if row and row["voicemail_pin_enc"] else ""

    # A mailbox that has to be longer than the digits (two lines both holding a
    # 101) still needs a pin, and the customer reads it off the same sheet. The
    # alias file records where it came from.
    VOICEMAIL_PIN_ALIASES_KEY = "voicemail_pin_aliases"

    def _voicemail_aliases(self) -> dict:
        try:
            stored = json.loads(self.get_settings().get(self.VOICEMAIL_PIN_ALIASES_KEY) or "{}")
        except (TypeError, ValueError):
            return {}
        if not isinstance(stored, dict):
            return {}
        aliases = {}
        for mailbox, source in stored.items():
            row = self._extension_row(str(source))
            if row:
                aliases[str(mailbox)] = row
        return aliases

    def alias_voicemail_pin(self, mailbox: str, source: str) -> None:
        """Remember that this mailbox's pin is the one of `source`."""
        mailbox, source = str(mailbox), str(source)
        if mailbox == source:
            return
        try:
            stored = json.loads(self.get_settings().get(self.VOICEMAIL_PIN_ALIASES_KEY) or "{}")
        except (TypeError, ValueError):
            stored = {}
        if not isinstance(stored, dict):
            stored = {}
        if stored.get(mailbox) == source:
            return
        stored[mailbox] = source
        with self._connect() as db:
            db.execute(
                "INSERT INTO settings(`key`,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=CURRENT_TIMESTAMP",
                (self.VOICEMAIL_PIN_ALIASES_KEY, json.dumps(stored, sort_keys=True)),
            )

    @staticmethod
    def _validate_config_value(value: str, field: str, max_length: int = 255) -> str:
        value = str(value or "").strip()
        if not value or len(value) > max_length or any(char in value for char in "\r\n;#"):
            raise ValueError(f"Invalid {field}")
        return value

    @staticmethod
    def _validate_provider_server(value: str) -> str:
        value = str(value or "").strip()
        if not value or len(value) > 255 or any(char in value for char in "\r\n;/\\@ "):
            raise ValueError("Invalid provider server")
        return value
