""" Email configuration and voicemail delivery bookkeeping. """
from __future__ import annotations

import re
import time

from datetime import datetime, timezone


class SettingsEmailMixin:
    def update_user_email(self, user_id: int, email: str):
        email = str(email or "").strip().lower()
        if email and (len(email) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email)):
            raise ValueError("Email is invalid")
        with self._connect() as db:
            row = db.execute("SELECT email,extension,role FROM admin_users WHERE id=?", (int(user_id),)).fetchone()
            db.execute("UPDATE admin_users SET email=?,updated_at=CURRENT_TIMESTAMP WHERE id=?", (email, int(user_id)))
            if row and row["role"] == "user" and row["extension"]:
                mailbox = self._profile_mailbox(db, row["extension"])
                self._sync_profile_mailbox_email(db, mailbox, user_id, row["email"], email)

    def _init_voicemail_recipient_cutover(self, db):
        """Start automatic account-recipient delivery without emailing old audio.

        A legacy blank address could mean either unconfigured or deliberately
        blank. The approved upgrade sends only newly recorded messages using the
        associated account. A durable, atomic marker keeps multiple API/ARI
        workers and restarts from moving the cutover forward.
        """
        insert = "INSERT IGNORE" if self.database.is_mysql else "INSERT OR IGNORE"
        db.execute(
            f"{insert} INTO settings(`key`,value) VALUES(?,?)",
            ("voicemail_associated_email_since_ms", str(int(time.time() * 1000))),
        )

    @staticmethod
    def _migrate_email_to_elastic(db):
        """Upgrade old settings automatically, including keys saved in the old form.

        The key ciphertext, sender and opt-in remain untouched. The one-time
        marker retries definite SendGrid client rejections such as HTTP 401.
        Accepted mail and ambiguous network failures are left alone; an old
        client can never switch the running sender back to SendGrid.
        """
        first = db.execute("INSERT OR IGNORE INTO settings(`key`,value) VALUES('elastic_email_only_v1','true')")
        db.execute("UPDATE email_config SET provider='elasticemail' WHERE provider<>'elasticemail' OR provider IS NULL")
        if first.rowcount:
            # HTTP 4xx responses were rejected before acceptance. Do not reset
            # timeouts or other ambiguous failures: they may have been accepted.
            db.execute("UPDATE voicemail_deliveries SET attempts=0,last_error=NULL "
                       "WHERE status='failed' AND last_error LIKE ?", ("SendGrid HTTP 4%",))

    def get_email_config(self, include_key: bool = False):
        from cryptography.fernet import InvalidToken

        with self._connect() as db:
            row = db.execute("SELECT sendgrid_api_key_enc,from_email,from_name,enabled,transcription_enabled,updated_at FROM email_config WHERE id=1").fetchone()
        # There is only one email sender. The name of the encrypted column is
        # historical; an Elastic key saved in the old UI remains usable.
        result = {"provider": "elasticemail", "from_email": "", "from_name": "EngineerIP Voicemail", "enabled": False,
                  "has_api_key": False, "transcription_enabled": False}
        if row:
            result.update({"from_email": row["from_email"], "from_name": row["from_name"],
                           "enabled": bool(row["enabled"]), "has_api_key": bool(row["sendgrid_api_key_enc"]),
                           "transcription_enabled": bool(row["transcription_enabled"]),
                           "updated_at": row["updated_at"]})
            if include_key:
                try:
                    result["api_key"] = self.decrypt(row["sendgrid_api_key_enc"]) if row["sendgrid_api_key_enc"] else ""
                except InvalidToken:
                    result["api_key"] = ""
                    result["api_key_error"] = "Saved email API key cannot be decrypted. Restore the original SECRET_KEY or save a replacement Elastic Email key."
        return result

    def save_email_config(self, data):
        if not isinstance(data, dict):
            raise ValueError("Email configuration must be an object")
        # Preserve ciphertext without decrypting: blank retains the existing key,
        # while replacing a key still works after SECRET_KEY has changed.
        with self._connect() as db:
            row = db.execute("SELECT provider,sendgrid_api_key_enc,from_email,from_name,enabled,transcription_enabled,updated_at FROM email_config WHERE id=1").fetchone()
            old = dict(row) if row else {}
            # Older cached pages can still submit provider=sendgrid; ignore it.
            # No request is allowed to select or send through another provider.
            provider = "elasticemail"

            def flag(name):
                value = data.get(name, bool(old.get(name, False)))
                if not isinstance(value, (bool, int)) or value not in (0, 1):
                    raise ValueError(f"{name} must be true or false")
                return bool(value)

            enabled = flag("enabled")
            transcription_enabled = flag("transcription_enabled")
            from_email = str(data.get("from_email", old.get("from_email", ""))).strip().lower()
            from_name = str(data.get("from_name", old.get("from_name", "EngineerIP Voicemail"))).strip()[:120]
            if from_email and (len(from_email) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", from_email)):
                raise ValueError("From email is invalid")
            if "\r" in from_name or "\n" in from_name:
                raise ValueError("Sender name cannot contain line breaks")
            key = str(data.get("api_key") or "").strip()
            if len(key) > 512 or re.search(r"\s", key):
                raise ValueError("Paste the API key only, without Bearer, spaces or line breaks")
            # A recognizable SendGrid credential must never be forwarded to a
            # different service. An Elastic key saved under the old UI is kept.
            if key.upper().startswith("SG."):
                raise ValueError("This looks like a SendGrid key. Enter an Elastic Email API key instead")
            encrypted = self.encrypt(key) if key else old.get("sendgrid_api_key_enc", "")
            if enabled and (not encrypted or not from_email):
                raise ValueError("Elastic Email API key and verified from email are required")
            db.execute("INSERT INTO email_config(id,provider,sendgrid_api_key_enc,from_email,from_name,enabled,transcription_enabled) "
                       "VALUES(1,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET provider=excluded.provider,sendgrid_api_key_enc=excluded.sendgrid_api_key_enc,"
                       "from_email=excluded.from_email,from_name=excluded.from_name,enabled=excluded.enabled,"
                       "transcription_enabled=excluded.transcription_enabled,updated_at=CURRENT_TIMESTAMP",
                       (provider, encrypted, from_email, from_name, int(enabled), int(transcription_enabled)))
            if (old.get("provider", "elasticemail") != provider or encrypted != old.get("sendgrid_api_key_enc", "")
                    or from_email != old.get("from_email", "") or (enabled and not old.get("enabled"))):
                db.execute("UPDATE voicemail_deliveries SET attempts=0 WHERE status='failed'")

    def claim_voicemail_delivery(self, fingerprint: str, mailbox: str, recipient: str, *, legacy_fingerprint: str | None = None, received_at: str | None = None) -> bool:
        with self._connect() as db:
            # Pre-v2 IDs used only mailbox+audio. Keep their accepted history
            # without letting that hash suppress a later, distinct call with
            # identical audio. Convert with the DB's clock/timezone convention.
            if legacy_fingerprint and received_at:
                epoch = "UNIX_TIMESTAMP(COALESCE(delivered_at,updated_at))" if self.database.is_mysql else "CAST(strftime('%s',COALESCE(delivered_at,updated_at)) AS INTEGER)"
                legacy = db.execute(f"SELECT {epoch} AS accepted_at FROM voicemail_deliveries WHERE fingerprint=? AND status='delivered'", (legacy_fingerprint,)).fetchone()
                if legacy and legacy["accepted_at"] is not None:
                    try:
                        received = datetime.fromisoformat(received_at)
                        if received.tzinfo is None:
                            received = received.replace(tzinfo=timezone.utc)
                        if received.timestamp() <= float(legacy["accepted_at"]):
                            return False
                    except (ValueError, TypeError):
                        return False  # Unknown legacy identity: do not re-mail.

            inserted = db.execute("INSERT OR IGNORE INTO voicemail_deliveries(fingerprint,mailbox,recipient,status,attempts) VALUES(?,?,?,'pending',1)",
                                  (fingerprint, mailbox, recipient))
            if inserted.rowcount:
                return True
            # Atomic lease/retry claim, including multiple notifier instances.
            # Use the DB clock so a host timezone/clock difference cannot expire
            # another worker's lease. The lease exceeds normal HTTP timeouts.
            retry_time = "(CURRENT_TIMESTAMP - INTERVAL 60 SECOND)" if self.database.is_mysql else "datetime('now','-60 seconds')"
            stale_time = "(CURRENT_TIMESTAMP - INTERVAL 10 MINUTE)" if self.database.is_mysql else "datetime('now','-10 minutes')"
            claimed = db.execute(
                "UPDATE voicemail_deliveries SET status='pending',recipient=?,attempts=attempts+1,updated_at=CURRENT_TIMESTAMP "
                f"WHERE fingerprint=? AND attempts<5 AND ((status='failed' AND updated_at<={retry_time}) "
                f"OR (status='pending' AND updated_at<={stale_time}))", (recipient, fingerprint))
            return bool(claimed.rowcount)

    def finish_voicemail_delivery(self, fingerprint: str, success: bool, error: str | None = None, transcription_status: str = "disabled"):
        with self._connect() as db:
            db.execute("UPDATE voicemail_deliveries SET status=?,last_error=?,transcription_status=?,delivered_at=CASE WHEN ? THEN CURRENT_TIMESTAMP ELSE delivered_at END,updated_at=CURRENT_TIMESTAMP WHERE fingerprint=?",
                       ("delivered" if success else "failed", error, transcription_status, int(success), fingerprint))

    def list_voicemail_deliveries(self, limit: int = 50):
        with self._connect() as db:
            rows = db.execute("SELECT fingerprint,mailbox,recipient,status,attempts,last_error,transcription_status,delivered_at,updated_at FROM voicemail_deliveries ORDER BY updated_at DESC LIMIT ?", (min(100, max(1, limit)),)).fetchall()
        return [dict(row) for row in rows]
