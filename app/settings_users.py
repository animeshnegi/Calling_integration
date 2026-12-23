""" Users and authentication: bootstrap, sign-in, user CRUD. """
from __future__ import annotations

import os
import re
import time

from werkzeug.security import check_password_hash, generate_password_hash

from .admin_helpers import extension_digits, extension_scope, same_account

class SettingsUsersMixin:
    def ensure_bootstrap_admin(self, username, password):
        if not username or not password:
            return
        with self._connect() as db:
            if db.execute("SELECT id FROM admin_users LIMIT 1").fetchone() is None:
                db.execute(
                    "INSERT INTO admin_users(username,password_hash,role) VALUES(?,?,'admin')",
                    (username, generate_password_hash(password, method="scrypt")),
                )

    def bootstrap_telephony(self, config):
        with self._connect() as db:
            if db.execute("SELECT 1 FROM settings WHERE `key`='bootstrap_complete'").fetchone():
                # Complete an older bootstrap without overwriting administrator changes.
                allowed_ips = os.getenv("IPCOMMS_ALLOWED_IPS", "").strip()
                if allowed_ips:
                    db.execute(
                        "UPDATE sip_providers SET allowed_ips=? WHERE name='IPComms' AND (allowed_ips='' OR allowed_ips IS NULL)",
                        (self._validate_allowed_ips(allowed_ips),),
                    )
                return
            for ext in config.ASTERISK_EXTENSIONS:
                password = os.getenv(f"EXTENSION_{ext}_PASSWORD", "")
                if password:
                    db.execute(
                        """INSERT OR IGNORE INTO extensions
                        (extension,display_name,sip_username,sip_password_enc,webrtc_enabled,recording_enabled,active)
                        VALUES(?,?,?,?,?,?,1)""",
                        (ext, "", ext, self.encrypt(password), 0, 0),
                    )
            did = os.getenv("IPCOMMS_DID", "").strip()
            if did:
                db.execute(
                    """INSERT OR IGNORE INTO phone_numbers
                    (number,provider,description,inbound_extension,active) VALUES(?,?,?,?,1)""",
                    (did, "IPComms", "Primary DID", config.DEFAULT_EXTENSION),
                )
            if os.getenv("IPCOMMS_SIP_SERVER") and os.getenv("IPCOMMS_SIP_USERNAME"):
                existing = db.execute("SELECT id FROM sip_providers WHERE name='IPComms'").fetchone()
                if existing is None:
                    db.execute(
                        """INSERT INTO sip_providers(name,server,port,username,password_enc,transport,codecs,allowed_ips,active)
                        VALUES(?,?,?,?,?,?,?,?,1)""",
                        (
                            "IPComms",
                            os.getenv("IPCOMMS_SIP_SERVER", ""),
                            int(os.getenv("IPCOMMS_SIP_PORT", "5060")),
                            os.getenv("IPCOMMS_SIP_USERNAME", ""),
                            self.encrypt(os.getenv("IPCOMMS_SIP_PASSWORD", "")),
                            "udp",
                            "ulaw,alaw",
                            self._validate_allowed_ips(os.getenv("IPCOMMS_ALLOWED_IPS", "")),
                        ),
                    )
            db.execute("INSERT INTO settings(`key`,value) VALUES('bootstrap_complete','true')")

    def authenticate(self, username, password):
        with self._connect() as db:
            row = db.execute(
                "SELECT id,username,email,extension,role,password_hash FROM admin_users WHERE username=? AND active=1",
                (username,),
            ).fetchone()
        if not row or not check_password_hash(row["password_hash"], password):
            return None
        return {"id": row["id"], "username": row["username"], "email": row["email"], "extension": row["extension"], "role": row["role"]}

    def get_user(self, user_id):
        with self._connect() as db:
            row = db.execute("SELECT id,username,email,extension,role,active FROM admin_users WHERE id=?", (int(user_id),)).fetchone()
        return dict(row) if row else None

    def set_admin_password(self, user_id, password):
        with self._connect() as db:
            db.execute(
                "UPDATE admin_users SET password_hash=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (generate_password_hash(password, method="scrypt"), user_id),
            )

    def _account_label(self, owner_user_id: int | None) -> str:
        """How an account is named in a message: its company, or the platform."""
        if owner_user_id is None:
            return "the platform"
        with self._connect() as db:
            row = db.execute("SELECT username,company_name FROM admin_users WHERE id=?", (int(owner_user_id),)).fetchone()
        if not row:
            return "another account"
        return str(row["company_name"] or row["username"] or "another account")
    def list_users(self):
        with self._connect() as db:
            rows = db.execute("SELECT id,username,email,extension,full_name,company_name,job_role,phone,role,active,created_at,updated_at FROM admin_users ORDER BY username").fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def _profile_mailbox(db, extension):
        """Resolve a profile to exactly one active mailbox, never guess digits."""
        key = str(extension or "").strip()
        digits, scope = extension_digits(key), extension_scope(key)
        if not digits:
            return None
        rows = db.execute(
            "SELECT id,extension,phone_number_id,owner_user_id,voicemail_email,voicemail_email_mode,active "
            "FROM extensions WHERE extension=?", (digits,),
        ).fetchall()
        if scope:
            line = db.execute("SELECT id FROM phone_numbers WHERE number=?", (scope,)).fetchone()
            rows = [row for row in rows if line and row["phone_number_id"] == line["id"]]
        # Include inactive rows in the ambiguity check. A previously assigned,
        # now-inactive mailbox must not be mistaken for a different active one.
        return rows[0] if len(rows) == 1 and rows[0]["active"] else None

    @staticmethod
    def _sync_profile_mailbox_email(db, mailbox, user_id, old_email, email):
        if not mailbox or mailbox["voicemail_email_mode"] == "off":
            return
        owner = mailbox["owner_user_id"]
        if owner is not None and not same_account(owner, user_id):
            return
        current = str(mailbox["voicemail_email"] or "")
        # Respect a separately configured address. A blank row dynamically uses
        # its owner or exact profile association, so never turn it into an
        # explicit override (which would also bypass the new-message cutoff).
        if not current or current != old_email:
            return
        since = int(time.time() * 1000) if not email else 0
        db.execute(
            "UPDATE extensions SET voicemail_email=?,voicemail_email_auto_since_ms="
            "CASE WHEN ?=0 THEN voicemail_email_auto_since_ms ELSE ? END,updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (email, since, since, int(mailbox["id"])),
        )

    @staticmethod
    def _profile_association_cutover(db, mailbox, old_extension, new_extension):
        if (mailbox is not None and mailbox["owner_user_id"] is None and not mailbox["voicemail_email"]
                and mailbox["voicemail_email_mode"] == "auto" and str(old_extension or "") != new_extension):
            # Explicitly attaching a profile later must not send recordings from
            # before that user was attached to this ownerless mailbox.
            db.execute("UPDATE extensions SET voicemail_email_auto_since_ms=? WHERE id=?",
                       (int(time.time() * 1000), int(mailbox["id"])))

    def save_user(self, data, current_user_id: int | None = None):
        username = str(data.get("username", "")).strip().lower()
        email = str(data.get("email", "")).strip().lower()
        extension = str(data.get("extension", "")).strip()
        role = str(data.get("role", "user")).strip().lower()
        password = str(data.get("password") or "")
        full_name = str(data.get("full_name", "")).strip()[:120]
        company_name = str(data.get("company_name", "")).strip()[:160]
        job_role = str(data.get("job_role", "")).strip()[:120]
        phone = str(data.get("phone", "")).strip()[:30]
        if phone and not re.fullmatch(r"\+?[0-9 ()-]{7,30}", phone):
            raise ValueError("Phone number is invalid")
        if not re.fullmatch(r"[a-z0-9._-]{3,80}", username):
            raise ValueError("Username must be 3–80 letters, numbers, dots, underscores, or hyphens")
        if len(email) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
            raise ValueError("A valid user email is required")
        if role not in {"admin", "user"}:
            raise ValueError("Role must be admin or user")
        with self._connect() as db:
            mailbox_row = self._profile_mailbox(db, extension) if extension else None
            if extension and mailbox_row is None:
                raise ValueError("User extension must be active and unambiguous")
            user_id = data.get("id")
            existing = db.execute("SELECT id,password_hash,email,extension FROM admin_users WHERE id=?", (int(user_id),)).fetchone() if user_id else None
            if (role == "user" and mailbox_row is not None and mailbox_row["owner_user_id"] is not None
                    and not same_account(mailbox_row["owner_user_id"], existing["id"] if existing else None)):
                raise ValueError("User extension belongs to another customer")
            if not existing and len(password) < 14:
                raise ValueError("A new user password must be at least 14 characters")
            if password and not 14 <= len(password) <= 256:
                raise ValueError("Password must be between 14 and 256 characters")
            password_hash = generate_password_hash(password, method="scrypt") if password else existing["password_hash"]
            active = int(bool(data.get("active", True)))
            if existing and current_user_id == existing["id"] and (not active or role != "admin"):
                raise ValueError("You cannot disable or demote your own administrator account")
            if existing:
                prior = db.execute("SELECT role,active FROM admin_users WHERE id=?", (existing["id"],)).fetchone()
                if prior and prior["role"] == "admin" and prior["active"] and (role != "admin" or not active):
                    count = db.execute("SELECT COUNT(*) FROM admin_users WHERE role='admin' AND active=1").fetchone()[0]
                    if count <= 1:
                        raise ValueError("At least one active administrator is required")
            conflict = db.execute("SELECT id FROM admin_users WHERE username=?", (username,)).fetchone()
            if conflict and (not existing or conflict["id"] != existing["id"]):
                raise ValueError("Username already exists")
            email_conflict = db.execute("SELECT id FROM admin_users WHERE email=?", (email,)).fetchone()
            if email_conflict and (not existing or email_conflict["id"] != existing["id"]):
                raise ValueError("Email address already has an account")
            if existing:
                db.execute("UPDATE admin_users SET username=?,email=?,extension=?,full_name=?,company_name=?,job_role=?,phone=?,role=?,active=?,password_hash=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                           (username, email, extension, full_name, company_name, job_role, phone, role, active, password_hash, existing["id"]))
                if role == "user" and extension and email:
                    self._sync_profile_mailbox_email(db, mailbox_row, existing["id"], existing["email"], email)
                    self._profile_association_cutover(db, mailbox_row, existing["extension"], extension)
                return existing["id"]
            user_id = db.execute("INSERT INTO admin_users(username,email,extension,full_name,company_name,job_role,phone,role,active,password_hash) VALUES(?,?,?,?,?,?,?,?,?,?)",
                                 (username, email, extension, full_name, company_name, job_role, phone, role, active, password_hash)).lastrowid
            if role == "user" and extension and email:
                self._sync_profile_mailbox_email(db, mailbox_row, user_id, "", email)
                self._profile_association_cutover(db, mailbox_row, "", extension)
            return user_id

    def delete_user(self, user_id: int, current_user_id: int):
        if int(user_id) == int(current_user_id):
            raise ValueError("You cannot delete your own account")
        with self._connect() as db:
            account = db.execute("SELECT role FROM admin_users WHERE id=?", (int(user_id),)).fetchone()
            if account and account["role"] == "admin":
                # Administrators manage the platform; the panel offers no way to
                # remove one, and the API refuses it for the same reason.
                raise ValueError("Administrator accounts cannot be deleted")
            if db.execute("SELECT 1 FROM phone_numbers WHERE owner_user_id=?", (int(user_id),)).fetchone():
                raise ValueError("Reassign or discontinue this customer's phone numbers before deleting the account")
            if db.execute("SELECT 1 FROM extensions WHERE owner_user_id=?", (int(user_id),)).fetchone():
                raise ValueError("Delete or reassign this customer's extensions before deleting the account")
            user = db.execute("SELECT role,active FROM admin_users WHERE id=?", (int(user_id),)).fetchone()
            if user and user["role"] == "admin" and user["active"]:
                count = db.execute("SELECT COUNT(*) FROM admin_users WHERE role='admin' AND active=1").fetchone()[0]
                if count <= 1:
                    raise ValueError("At least one active administrator is required")
            result = db.execute("DELETE FROM admin_users WHERE id=?", (int(user_id),))
            if result.rowcount == 0:
                raise ValueError("User not found")
