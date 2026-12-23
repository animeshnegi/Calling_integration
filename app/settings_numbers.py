""" Phone numbers, outbound caller ID and number lifecycle. """
from __future__ import annotations

import json
import time


from .admin_helpers import extension_digits, extension_key, extension_scope, same_account

class SettingsNumbersMixin:
    def list_numbers(self, owner_user_id: int | None = None):
        with self._connect() as db:
            db.execute("UPDATE phone_numbers SET active=0,updated_at=CURRENT_TIMESTAMP WHERE discontinue_at!='' AND date(discontinue_at)<=date('now') AND active=1")
            where = " WHERE owner_user_id=?" if owner_user_id is not None else ""
            rows = db.execute(
                f"SELECT id,number,provider,description,inbound_extension,default_outbound,active,owner_user_id,monthly_price_cents,billing_start,billing_cycle_day,discontinue_at FROM phone_numbers{where} ORDER BY number",
                (int(owner_user_id),) if owner_user_id is not None else (),
            ).fetchall()
        return [dict(r) for r in rows]

    def save_number(self, data):
        """Create or edit one phone number, with the extension its calls ring."""
        number = str(data.get("number", "")).strip()
        if not number.startswith("+") or not number[1:].isdigit() or not 8 <= len(number) <= 16:
            raise ValueError("Phone number must be in E.164 format")
        inbound = str(data.get("inbound_extension", "")).strip()
        owner_user_id = int(data["owner_user_id"]) if str(data.get("owner_user_id", "")).isdigit() else None
        try:
            price_cents = max(0, int(round(float(data.get("monthly_price", 5)) * 100)))
            cycle_day = min(28, max(1, int(data.get("billing_cycle_day", 1))))
        except (TypeError, ValueError) as exc:
            raise ValueError("Invalid billing price or cycle day") from exc
        claimed = None
        if inbound:
            # The link names one extension of this very number - `101` is this
            # line's 101 - and it is stored as its key so a later 101 elsewhere
            # cannot be confused with it.
            wanted = extension_digits(inbound)
            scope = extension_scope(inbound)
            if scope and scope != number:
                raise ValueError("Inbound extension belongs to another number")
            linked = self.resolve_extension(number, wanted, owner_user_id)
            if linked is None:
                # The link may name this customer's own extension that has no
                # line yet: the number the link names is the number that claims
                # it, which is exactly how a legacy install is migrated.
                candidates = [
                    row for row in self.unassigned_extensions(owner_user_id)
                    if row["digits"] == wanted and (owner_user_id is not None or row.get("owner_user_id") in (None, ""))
                ]
                if len(candidates) == 1:
                    claimed = linked = candidates[0]
                    line = self.extension_number_row(number)
                    if line is not None and not self._extension_free_on(int(line["id"]), wanted):
                        # The row has no line of its own and this line already
                        # answers those digits: claiming it would silently merge
                        # two devices, so nothing is written.
                        claimed = linked = None
                        raise ValueError(
                            f"Extension {wanted} is already used on {number} - choose a free extension number"
                        )
            if linked is not None:
                if not linked["active"] or (
                    linked["owner_user_id"] is not None and not same_account(linked["owner_user_id"], owner_user_id)
                ):
                    raise ValueError("Inbound extension must belong to the selected customer")
                inbound = str(linked["key"])
            else:
                # The extension is not on this line - it may be another number of
                # the same account, another customer's device, or not created yet.
                # The link stays inside this number: it is stored as this line's
                # own key and answers nothing - NOT IN SERVICE - until an
                # extension with those digits exists on this very number. Nothing
                # is borrowed from another line or another account.
                inbound = extension_key(wanted, number)
        with self._connect() as db:
            if owner_user_id and not db.execute("SELECT 1 FROM admin_users WHERE id=? AND role='user' AND active=1", (owner_user_id,)).fetchone():
                raise ValueError("Customer account is not active")
            existing_number = db.execute("SELECT id,owner_user_id FROM phone_numbers WHERE number=?", (number,)).fetchone()
            if existing_number and not same_account(existing_number["owner_user_id"], owner_user_id):
                # Keep recordings made for a former line owner out of future
                # emails, even if the line is later returned to that owner.
                db.execute("UPDATE extensions SET voicemail_email_resume_since_ms=? WHERE phone_number_id=?",
                           (int(time.time() * 1000), existing_number["id"]))
            if data.get("provider") and not db.execute(
                "SELECT 1 FROM sip_providers WHERE name=? AND active=1", (str(data.get("provider")).strip(),)
            ).fetchone():
                raise ValueError("Provider must be an active configured SIP provider")
            default_outbound = bool(data.get("default_outbound"))
            if default_outbound and not inbound:
                raise ValueError("A default outbound number must be assigned to an extension")
            if default_outbound:
                db.execute(
                    "UPDATE phone_numbers SET default_outbound=0,updated_at=CURRENT_TIMESTAMP WHERE inbound_extension=?",
                    (inbound,),
                )
            db.execute(
                """INSERT INTO phone_numbers(number,provider,description,inbound_extension,default_outbound,active,owner_user_id,monthly_price_cents,billing_start,billing_cycle_day,discontinue_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(number) DO UPDATE SET provider=excluded.provider,description=excluded.description,
                inbound_extension=excluded.inbound_extension,default_outbound=excluded.default_outbound,
                active=excluded.active,owner_user_id=excluded.owner_user_id,monthly_price_cents=excluded.monthly_price_cents,
                billing_start=excluded.billing_start,billing_cycle_day=excluded.billing_cycle_day,discontinue_at=excluded.discontinue_at,
                updated_at=CURRENT_TIMESTAMP""",
                (
                    number,
                    str(data.get("provider", "")).strip()[:80],
                    str(data.get("description", "")).strip()[:160],
                    inbound[:64],
                    int(default_outbound),
                    int(bool(data.get("active", True))),
                    owner_user_id,
                    price_cents,
                    str(data.get("billing_start", "")).strip()[:10],
                    cycle_day,
                    str(data.get("discontinue_at", "")).strip()[:10],
                ),
            )
        if claimed is not None and not self._assign_extension_to_number(int(claimed["id"]), number):
            raise ValueError(
                f"Extension {extension_digits(claimed.get('extension'))} is already used on {number} - "
                "choose a free extension number"
            )
        self._adopt_unassigned_extensions(owner_user_id, number)
        return number

    def active_number(self, number: str):
        """One active phone number of the platform, by its E.164 text."""
        with self._connect() as db:
            row = db.execute(
                "SELECT number,provider,owner_user_id FROM phone_numbers WHERE number=? AND active=1",
                (str(number or "").strip(),),
            ).fetchone()
        return dict(row) if row else None

    def get_outbound_number(self, extension: str, requested: str | None = None):
        """The line an extension calls out on: the phone number it belongs to.

        Caller ID comes from the phone-number context, not from the extension:
        101 on +13025550001 presents that line and 101 on +13025550002 presents
        the other one, whichever handset is registered to either. There is no
        account-level fallback - an extension that has no line of its own has
        nothing to present, and the call is refused instead of borrowing the
        account's main line. A caller who wants a particular line names it, and
        that number has to be active and one of *this account's*, so nothing can
        ever present another customer's number. The platform's own devices (no
        customer, no number) present the line whose link names them.
        """
        row = self._extension_row(extension)
        if row is None:
            return None
        own_number = str(row.get("number") or "")
        owner = row.get("owner_user_id")
        with self._connect() as db:
            if own_number and not requested:
                found = db.execute(
                    "SELECT number,provider FROM phone_numbers WHERE number=? AND active=1", (own_number,)
                ).fetchone()
                return dict(found) if found else None
            if requested:
                found = db.execute(
                    "SELECT number,provider FROM phone_numbers WHERE number=? AND active=1 AND "
                    "(owner_user_id=? OR (owner_user_id IS NULL AND ? IS NULL))",
                    (requested, owner, owner),
                ).fetchone()
                return dict(found) if found else None
            if owner is None:
                found = db.execute(
                    "SELECT n.number,n.provider FROM phone_numbers n WHERE n.active=1 AND n.inbound_extension=? "
                    "ORDER BY n.default_outbound DESC,n.id LIMIT 1",
                    (str(row["key"]),),
                ).fetchone()
                return dict(found) if found else None
        # No line of its own and no line named: nothing is presented, and the
        # dial plan's OUTBOUND_TRUNK stays empty, so the call is politely refused.
        return None

    def set_default_outbound_number(self, extension: str, number: str):
        """Mark one of the account's lines as the number its calls present.

        The caller ID belongs to the phone number, so the flag is asserted on the
        line itself: an extension may only point at a number that is its own line
        or one of its account's, and the account's previous default is cleared.
        """
        row = self._extension_row(extension)
        if row is None:
            raise ValueError("Extension not found")
        owner = row.get("owner_user_id")
        with self._connect() as db:
            target = db.execute(
                "SELECT number,owner_user_id FROM phone_numbers WHERE number=? AND active=1", (str(number),)
            ).fetchone()
            if target is None or not same_account(target["owner_user_id"], owner):
                raise ValueError("Number is not assigned to this extension")
            if row.get("number") and str(row["number"]) != str(target["number"]):
                raise ValueError("Number is not assigned to this extension")
            if owner is None:
                db.execute("UPDATE phone_numbers SET default_outbound=0,updated_at=CURRENT_TIMESTAMP WHERE owner_user_id IS NULL")
            else:
                db.execute(
                    "UPDATE phone_numbers SET default_outbound=0,updated_at=CURRENT_TIMESTAMP WHERE owner_user_id=?",
                    (int(owner),),
                )
            db.execute("UPDATE phone_numbers SET default_outbound=1,updated_at=CURRENT_TIMESTAMP WHERE number=?", (str(number),))

    def delete_number(self, number, cascade: bool = True):
        """Remove a number and, by default, the line provisioned for it.

        A number carries its own extension set, so deleting it takes that set down
        with it - unless another number still rings one of those extensions, or an
        extension is a customer's call default. Extensions of other numbers, and
        other customers' extensions with the same digits, are never touched.
        """
        number = str(number).strip()
        with self._connect() as db:
            row = db.execute(
                "SELECT number,inbound_extension,owner_user_id FROM phone_numbers WHERE number=?", (number,)
            ).fetchone()
            if not row:
                raise ValueError("Phone number not found")
            # The rows are captured by id *before* the number goes: after that
            # their (digits, number) lookup no longer finds them, and an extension
            # that survived its own line would become a numberless row whose bare
            # digits are ambiguous.
            line = [
                (int(item["id"]), str(item["key"])) for item in self.list_extensions()
                if item["number"] == number
            ]
            db.execute("DELETE FROM phone_numbers WHERE number=?", (number,))
            db.execute("DELETE FROM call_routes WHERE phone_number=?", (number,))
        if not cascade:
            # The extensions stay, with no line: unreachable until an operator
            # puts them on a number, and visible as such in the console.
            with self._connect() as db:
                db.execute(
                    "UPDATE extensions SET phone_number_id=NULL,updated_at=CURRENT_TIMESTAMP "
                    "WHERE phone_number_id IS NULL OR phone_number_id NOT IN (SELECT id FROM phone_numbers)"
                )
            return
        for extension_id, key in line:
            digits = extension_digits(key)
            with self._connect() as db:
                # Another line keeping this extension alive would have to name it
                # by its key: the digits alone mean a different 101 on a different
                # line now, so another line's own `101@<its number>` link is not a
                # reference to this device.
                still_linked = db.execute(
                    "SELECT 1 FROM phone_numbers WHERE inbound_extension=?", (key,)
                ).fetchone()
                if still_linked:
                    continue
                # A device account names this key, or the digits while its own
                # number pinned the line - and that number is the one going away.
                db.execute(
                    "DELETE FROM customer_sip_accounts WHERE extension=? OR (extension=? AND phone_number=?)",
                    (key, digits, number),
                )
            self._drop_extension_from_call_defaults(key)
            if self.extension_is_a_call_default(key):
                # Still load-bearing: leave it in place rather than break the
                # account's call defaults.
                continue
            self._delete_extension_by_id(extension_id, key)
        self._release_dangling_extensions()

    def _delete_extension_by_id(self, extension_id: int, key: str) -> None:
        """Delete one extension row by its id, with every reference to it.

        Used while a line is being taken down: the row has to be found by id,
        because the number it answered on is already gone and (digits, number) no
        longer names it. The checks the public `delete_extension()` makes - a link
        still pointing at it, a customer's call default - are the caller's, and
        the row's own key is what a flow or a group names.
        """
        with self._connect() as db:
            if db.execute("SELECT 1 FROM extensions WHERE id=?", (int(extension_id),)).fetchone() is None:
                return
            db.execute("DELETE FROM extensions WHERE id=?", (int(extension_id),))
            for group in db.execute("SELECT id,members FROM extension_groups").fetchall():
                members = [ext for ext in str(group["members"] or "").split(",") if ext and ext != key]
                if len(members) != len(str(group["members"] or "").split(",")):
                    db.execute(
                        "UPDATE extension_groups SET members=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                        (",".join(members), group["id"]),
                    )
            db.execute("DELETE FROM routing_flows WHERE target_type='extension' AND target=?", (key,))

    def _release_dangling_extensions(self) -> None:
        """No row may keep pointing at a phone number that no longer exists.

        A row that survived its line - because another link names it, or a call
        default still uses it - would otherwise read as a numberless row under
        its *bare digits*: a second identity for the digits that is not a device
        anywhere. Released, it is plainly an extension with no line, which is
        what the number column then honestly shows.
        """
        with self._connect() as db:
            db.execute(
                "UPDATE extensions SET phone_number_id=NULL,updated_at=CURRENT_TIMESTAMP "
                "WHERE phone_number_id IS NOT NULL AND phone_number_id NOT IN (SELECT id FROM phone_numbers)"
            )

    def _drop_extension_from_call_defaults(self, extension: str) -> None:
        """Clear customer call-default entries that point at this extension."""
        extension = str(extension)
        try:
            stored = json.loads(self.get_settings().get(self.CALL_DEFAULTS_KEY) or "{}")
        except (TypeError, ValueError):
            return
        changed = False
        for entry in stored.values():
            if not isinstance(entry, dict):
                continue
            for field in ("outbound", "fallback"):
                value = str(entry.get(field) or "")
                # The key only. Clearing every bare `101` while one line is
                # taken down would silently drop another line's default - a
                # different device that happens to read the same. A row with no
                # number of its own is named by its digits, which *is* its key.
                if value and value == extension:
                    entry[field] = ""
                    changed = True
        if changed:
            with self._connect() as db:
                db.execute(
                    "INSERT INTO settings(`key`,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=CURRENT_TIMESTAMP",
                    (self.CALL_DEFAULTS_KEY, json.dumps(stored)),
                )
