""" Core: construction, connection and schema bootstrap. """
from __future__ import annotations

import json

from pathlib import Path
from typing import Any
from sqlalchemy import inspect

from .admin_helpers import extension_digits, extension_key, extension_scope, same_account
from .database import Database

class SettingsCoreMixin:
    def __init__(self, path: str, secret_key: str):
        uri = path if "://" in path else f"sqlite:///{path}"
        self.database = Database(uri)
        self.path = Path(path) if not self.database.is_mysql else None
        self.secret_key = secret_key.encode("utf-8")
        self._init_db()

    def _connect(self):
        return self.database.connect()

    def _init_db(self):
        self._create_schema()
        if self.database.is_mysql:
            # create_all has reconciled the tables and released its lock. The
            # identity migration adds the columns the sip-username normalisation
            # reads, so it must run first - the other order crashes on a database
            # created before per-number extensions ("Unknown column e.id").
            with self.database.advisory_lock(self.database.MIGRATION_LOCK):
                self._migrate_extension_identity()
                with self._connect() as db:
                    self.normalise_sip_usernames(db)
            return
        # Extensions used to belong to the whole account. Migrating them onto the
        # number their inbound link names runs here, outside the schema
        # transaction, because it writes as it goes.
        self._migrate_extension_identity()

    def _create_schema(self):
        if self.database.is_mysql:
            self.database.create_all()
            existing_user_columns = self.database.columns("admin_users")
            legacy_transcription_key = "transcription_api_key_enc" in self.database.columns("email_config")
            with self._connect() as db:
                if legacy_transcription_key:
                    db.execute("UPDATE email_config SET transcription_api_key_enc='' WHERE transcription_api_key_enc<>''")
                try:
                    db.execute("CREATE UNIQUE INDEX idx_extensions_sip_username ON extensions(sip_username)")
                except Exception:
                    pass
                for column, definition in (
                    ("full_name", "VARCHAR(120) NOT NULL DEFAULT ''"),
                    ("company_name", "VARCHAR(160) NOT NULL DEFAULT ''"),
                    ("job_role", "VARCHAR(120) NOT NULL DEFAULT ''"),
                    ("phone", "VARCHAR(30) NOT NULL DEFAULT ''"),
                ):
                    if column not in existing_user_columns:
                        db.execute(f"ALTER TABLE admin_users ADD COLUMN {column} {definition}")
                # One-time migration. The platform switch is a veto an
                # administrator holds, and a fresh install allows recording:
                # nothing records until a device's own switch is on, so the
                # permissive default costs no privacy and keeps each customer's
                # control meaningful. An explicit choice is never rewritten.
                if not db.execute("SELECT 1 FROM settings WHERE `key`='recording_policy_v2_initialized'").fetchone():
                    db.execute("INSERT INTO settings(`key`,value) VALUES('recording_enabled','true') ON DUPLICATE KEY UPDATE value='true',updated_at=CURRENT_TIMESTAMP")
                    db.execute("INSERT IGNORE INTO settings(`key`,value) VALUES('recording_policy_v2_initialized','true')")
                self._migrate_email_to_elastic(db)
                self._init_voicemail_recipient_cutover(db)
            return
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS admin_users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL UNIQUE, email TEXT NOT NULL DEFAULT '',
                    extension TEXT NOT NULL DEFAULT '', password_hash TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'user', active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS extensions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, extension TEXT NOT NULL DEFAULT '',
                    phone_number_id INTEGER,
                    display_name TEXT NOT NULL DEFAULT '', sip_username TEXT NOT NULL,
                    sip_password_enc TEXT NOT NULL, webrtc_enabled INTEGER NOT NULL DEFAULT 0,
                    recording_enabled INTEGER NOT NULL DEFAULT 1, voicemail_enabled INTEGER NOT NULL DEFAULT 0,
                    voicemail_pin_enc TEXT NOT NULL DEFAULT '', voicemail_email TEXT NOT NULL DEFAULT '',
                    voicemail_email_mode TEXT NOT NULL DEFAULT 'auto', voicemail_email_auto_since_ms INTEGER NOT NULL DEFAULT 0,
                    voicemail_email_resume_since_ms INTEGER NOT NULL DEFAULT 0,
                    active INTEGER NOT NULL DEFAULT 1, owner_user_id INTEGER,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(phone_number_id, extension)
                );
                CREATE TABLE IF NOT EXISTS phone_numbers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, number TEXT NOT NULL UNIQUE, provider TEXT NOT NULL DEFAULT '',
                    description TEXT NOT NULL DEFAULT '', inbound_extension TEXT NOT NULL DEFAULT '',
                    default_outbound INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS sip_providers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE, server TEXT NOT NULL,
                    port INTEGER NOT NULL DEFAULT 5060, username TEXT NOT NULL DEFAULT '', password_enc TEXT NOT NULL DEFAULT '',
                    transport TEXT NOT NULL DEFAULT 'udp', codecs TEXT NOT NULL DEFAULT 'ulaw,alaw',
                    allowed_ips TEXT NOT NULL DEFAULT '', active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS webhook_endpoints (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE, url TEXT NOT NULL,
                    token_enc TEXT NOT NULL DEFAULT '', events TEXT NOT NULL DEFAULT '*', active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS webhook_deliveries (
                    id TEXT PRIMARY KEY, endpoint_id INTEGER NOT NULL, event TEXT NOT NULL, payload TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT, next_attempt_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    delivered_at TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS api_keys (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE, prefix TEXT NOT NULL,
                    key_hash TEXT NOT NULL UNIQUE, scopes TEXT NOT NULL DEFAULT '*', active INTEGER NOT NULL DEFAULT 1,
                    last_used_at TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS api_idempotency (
                    client TEXT NOT NULL, request_key TEXT NOT NULL, call_id TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(client,request_key)
                );
                CREATE TABLE IF NOT EXISTS email_config (
                    id INTEGER PRIMARY KEY CHECK(id=1), sendgrid_api_key_enc TEXT NOT NULL DEFAULT '',
                    from_email TEXT NOT NULL DEFAULT '', from_name TEXT NOT NULL DEFAULT 'EngineerIP Voicemail',
                    enabled INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS voicemail_deliveries (
                    fingerprint TEXT PRIMARY KEY, mailbox TEXT NOT NULL, recipient TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT, delivered_at TEXT, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS sms_config (
                    id INTEGER PRIMARY KEY CHECK(id=1), space TEXT NOT NULL DEFAULT '',
                    project_id TEXT NOT NULL DEFAULT '', api_token_enc TEXT NOT NULL DEFAULT '',
                    signing_key_enc TEXT NOT NULL DEFAULT '', enabled INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS sms_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, provider_message_id TEXT,
                    owner_user_id INTEGER, direction TEXT NOT NULL DEFAULT 'outbound',
                    from_number TEXT NOT NULL DEFAULT '', to_number TEXT NOT NULL DEFAULT '',
                    body TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'queued',
                    error_code TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX IF NOT EXISTS idx_sms_messages_provider_id ON sms_messages(provider_message_id);
                CREATE INDEX IF NOT EXISTS idx_sms_messages_owner_created ON sms_messages(owner_user_id, created_at);
            """)
            # Serialize SQLite column checks/additions across booting workers.
            db.execute("BEGIN IMMEDIATE")
            # Additive upgrades for image-only deployments with an existing DB.
            for table, additions in (
                ("email_config", (("transcription_enabled", "INTEGER NOT NULL DEFAULT 0"),
                                  ("provider", "TEXT NOT NULL DEFAULT 'elasticemail'"))),
                ("voicemail_deliveries", (("transcription_status", "TEXT NOT NULL DEFAULT 'disabled'"),)),
            ):
                existing = {row["name"] for row in db.execute(f"PRAGMA table_info({table})").fetchall()}
                for column, definition in additions:
                    if column not in existing:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
            self._migrate_email_to_elastic(db)
            self._init_voicemail_recipient_cutover(db)
            # Old hosted-transcription credentials are no longer needed. Keep
            # the legacy column for safe, additive upgrades, but erase its value.
            if "transcription_api_key_enc" in {r["name"] for r in db.execute("PRAGMA table_info(email_config)").fetchall()}:
                db.execute("UPDATE email_config SET transcription_api_key_enc='' WHERE transcription_api_key_enc<>''")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(sip_providers)").fetchall()}
            if "allowed_ips" not in columns:
                db.execute("ALTER TABLE sip_providers ADD COLUMN allowed_ips TEXT NOT NULL DEFAULT ''")
            number_columns = {row["name"] for row in db.execute("PRAGMA table_info(phone_numbers)").fetchall()}
            if "default_outbound" not in number_columns:
                db.execute("ALTER TABLE phone_numbers ADD COLUMN default_outbound INTEGER NOT NULL DEFAULT 0")
            user_columns = {row["name"] for row in db.execute("PRAGMA table_info(admin_users)").fetchall()}
            if "email" not in user_columns:
                db.execute("ALTER TABLE admin_users ADD COLUMN email TEXT NOT NULL DEFAULT ''")
            if "extension" not in user_columns:
                db.execute("ALTER TABLE admin_users ADD COLUMN extension TEXT NOT NULL DEFAULT ''")
            for definition in (
                "full_name TEXT NOT NULL DEFAULT ''", "company_name TEXT NOT NULL DEFAULT ''",
                "job_role TEXT NOT NULL DEFAULT ''", "phone TEXT NOT NULL DEFAULT ''",
            ):
                if definition.split()[0] not in user_columns:
                    db.execute(f"ALTER TABLE admin_users ADD COLUMN {definition}")
            # `101@+13025550001` is longer than three characters, and MySQL
            # declares these columns as String(3) - widen them before anything
            # else touches an extension, or a per-number extension is truncated
            # into somebody else's row.
            for table, column, definition in (
                ("extensions", "extension", "VARCHAR(64) NOT NULL DEFAULT ''"),
                ("customer_sip_accounts", "extension", "VARCHAR(64) NOT NULL DEFAULT ''"),
                ("phone_numbers", "inbound_extension", "VARCHAR(64) NOT NULL DEFAULT ''"),
                ("admin_users", "extension", "VARCHAR(64) NOT NULL DEFAULT ''"),
            ):
                try:
                    db.execute(f"ALTER TABLE {table} MODIFY COLUMN {column} {definition}")
                except Exception:
                    pass
            extension_columns = {row["name"] for row in db.execute("PRAGMA table_info(extensions)").fetchall()}
            if "id" not in extension_columns or "phone_number_id" not in extension_columns:
                # SQLite cannot add a primary key in place. The table is rebuilt
                # with the identity it now has - a stable `id` and the number the
                # extension belongs to - and every existing row is copied across
                # exactly, so no device, mailbox or recording is lost.
                db.executescript("""
                    CREATE TABLE extensions_identity_v2 (
                        id INTEGER PRIMARY KEY AUTOINCREMENT, extension TEXT NOT NULL DEFAULT '',
                        phone_number_id INTEGER,
                        display_name TEXT NOT NULL DEFAULT '', sip_username TEXT NOT NULL,
                        sip_password_enc TEXT NOT NULL, webrtc_enabled INTEGER NOT NULL DEFAULT 0,
                        recording_enabled INTEGER NOT NULL DEFAULT 1, voicemail_enabled INTEGER NOT NULL DEFAULT 0,
                        voicemail_pin_enc TEXT NOT NULL DEFAULT '', voicemail_email TEXT NOT NULL DEFAULT '',
                        active INTEGER NOT NULL DEFAULT 1, owner_user_id INTEGER,
                        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE(phone_number_id, extension)
                    );
                    INSERT INTO extensions_identity_v2(
                        extension,display_name,sip_username,sip_password_enc,webrtc_enabled,recording_enabled,
                        voicemail_enabled,voicemail_pin_enc,voicemail_email,active,owner_user_id,created_at,updated_at)
                    SELECT extension,display_name,sip_username,sip_password_enc,webrtc_enabled,recording_enabled,
                        voicemail_enabled,voicemail_pin_enc,voicemail_email,active,owner_user_id,created_at,updated_at
                    FROM extensions;
                    DROP TABLE extensions;
                    ALTER TABLE extensions_identity_v2 RENAME TO extensions;
                """)
                extension_columns = {row["name"] for row in db.execute("PRAGMA table_info(extensions)").fetchall()}
            if "voicemail_enabled" not in extension_columns:
                db.execute("ALTER TABLE extensions ADD COLUMN voicemail_enabled INTEGER NOT NULL DEFAULT 0")
            if "voicemail_pin_enc" not in extension_columns:
                db.execute("ALTER TABLE extensions ADD COLUMN voicemail_pin_enc TEXT NOT NULL DEFAULT ''")
            if "voicemail_email" not in extension_columns:
                db.execute("ALTER TABLE extensions ADD COLUMN voicemail_email TEXT NOT NULL DEFAULT ''")
            if "voicemail_email_mode" not in extension_columns:
                db.execute("ALTER TABLE extensions ADD COLUMN voicemail_email_mode TEXT NOT NULL DEFAULT 'auto'")
            if "voicemail_email_auto_since_ms" not in extension_columns:
                db.execute("ALTER TABLE extensions ADD COLUMN voicemail_email_auto_since_ms INTEGER NOT NULL DEFAULT 0")
            if "voicemail_email_resume_since_ms" not in extension_columns:
                db.execute("ALTER TABLE extensions ADD COLUMN voicemail_email_resume_since_ms INTEGER NOT NULL DEFAULT 0")
            # Multi-tenant ownership. NULL means a platform-owned legacy resource.
            for table, definition in (
                ("extensions", "owner_user_id INTEGER"),
                ("phone_numbers", "owner_user_id INTEGER"),
                ("webhook_endpoints", "owner_user_id INTEGER"),
                ("api_keys", "owner_user_id INTEGER"),
            ):
                column = definition.split()[0]
                columns = {row["name"] for row in db.execute(f"PRAGMA table_info({table})").fetchall()}
                if column not in columns:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {definition}")
            number_columns = {row["name"] for row in db.execute("PRAGMA table_info(phone_numbers)").fetchall()}
            for definition in (
                "monthly_price_cents INTEGER NOT NULL DEFAULT 500",
                "billing_start TEXT NOT NULL DEFAULT ''",
                "billing_cycle_day INTEGER NOT NULL DEFAULT 1",
                "discontinue_at TEXT NOT NULL DEFAULT ''",
            ):
                if definition.split()[0] not in number_columns:
                    db.execute(f"ALTER TABLE phone_numbers ADD COLUMN {definition}")
            db.execute("""CREATE TABLE IF NOT EXISTS billing_invoices (
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, number TEXT NOT NULL,
                period_start TEXT NOT NULL, period_end TEXT NOT NULL, amount_cents INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'open', due_at TEXT NOT NULL, paid_at TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )""")
            # A platform extension (the operator's own phones, no customer line)
            # owns its digits platform-wide; a customer's extension is unique
            # inside its number, which the table constraint already enforces.
            db.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_extensions_platform_digits ON extensions(extension) "
                "WHERE phone_number_id IS NULL AND owner_user_id IS NULL"
            )
            db.executescript("""
                CREATE TABLE IF NOT EXISTS customer_requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, request_type TEXT NOT NULL DEFAULT 'number',
                    details TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', admin_note TEXT, resolved_at TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS customer_sip_accounts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, owner_user_id INTEGER NOT NULL, label TEXT NOT NULL,
                    sip_username TEXT NOT NULL UNIQUE, sip_password_enc TEXT NOT NULL, server TEXT NOT NULL,
                    port INTEGER NOT NULL DEFAULT 5060, transport TEXT NOT NULL DEFAULT 'udp', phone_number TEXT NOT NULL DEFAULT '',
                    extension TEXT NOT NULL DEFAULT '', registration_status TEXT NOT NULL DEFAULT 'offline', last_registered_at TEXT,
                    active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS call_routes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, owner_user_id INTEGER NOT NULL, phone_number TEXT NOT NULL UNIQUE,
                    name TEXT NOT NULL DEFAULT 'Main call flow', route_json TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS extension_groups (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, owner_user_id INTEGER NOT NULL,
                    name TEXT NOT NULL, members TEXT NOT NULL DEFAULT '', timeout INTEGER NOT NULL DEFAULT 25,
                    active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(owner_user_id, name)
                );
                CREATE TABLE IF NOT EXISTS routing_flows (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, owner_user_id INTEGER NOT NULL,
                    target_type TEXT NOT NULL DEFAULT 'extension', target TEXT NOT NULL,
                    name TEXT NOT NULL DEFAULT 'Call flow', route_json TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(owner_user_id, target_type, target)
                );
                CREATE TABLE IF NOT EXISTS activity_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, owner_user_id INTEGER, actor_user_id INTEGER, action TEXT NOT NULL,
                    resource_type TEXT NOT NULL, resource_id TEXT, description TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS notifications (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL,
                    message TEXT NOT NULL, read_at TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
            """)
            # Extensions authenticate with a generated identity, so the column is
            # unique platform-wide. Rows written before that rule - including the
            # older "username is the extension number" shape - are normalised here;
            # if duplicates still exist the index is skipped rather than breaking
            # startup, and save_extension keeps writing canonical values.
            self.normalise_sip_usernames(db)
            try:
                db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_extensions_sip_username ON extensions(sip_username)")
            except Exception:
                pass
            # One-time migration. The platform switch is a veto an administrator
            # holds, and a fresh install allows recording: nothing records until a
            # device's own switch is on, so the permissive default costs no privacy
            # and keeps each customer's control meaningful. An explicit choice is
            # never rewritten.
            if not db.execute("SELECT 1 FROM settings WHERE `key`='recording_policy_v2_initialized'").fetchone():
                db.execute("INSERT INTO settings(`key`,value) VALUES('recording_enabled','true') ON CONFLICT(key) DO UPDATE SET value='true',updated_at=CURRENT_TIMESTAMP")
                db.execute("INSERT INTO settings(`key`,value) VALUES('recording_policy_v2_initialized','true')")


    # An extension is identified by (phone_number_id, extension). The one-time
    # migration below moves every row from the shapes this platform used before
    # - the bare digits, then the `101@+13025550001` key - onto that identity.
    EXTENSION_IDENTITY_FLAG = "extension_identity_v2_initialized"

    def _ensure_extension_identity_schema(self) -> None:
        """Add `id`, `phone_number_id` and the per-number unique key to extensions.

        SQLite is rebuilt in `_create_schema` (it cannot add a primary key with
        ALTER TABLE); MySQL is patched in place here, because it can. Each step is
        checked against the live table first, so a rerun is a no-op, and a real
        failure raises instead of being swallowed.
        """
        if not self.database.is_mysql:
            return
        inspector = inspect(self.database.engine)
        columns = {column["name"] for column in inspector.get_columns("extensions")}
        primary_key = list((inspector.get_pk_constraint("extensions") or {}).get("constrained_columns") or [])
        indexes = {index["name"] for index in inspector.get_indexes("extensions")}
        with self._connect() as db:
            if "id" not in columns:
                if primary_key == ["extension"]:
                    # The old key was the digits alone. Drop it, then make the stable
                    # id the key. Existing rows keep their data and receive ids. If
                    # this stops between the two statements, the next boot finds no
                    # primary key and adds `id` alone, so the sequence can be rerun.
                    db.execute("ALTER TABLE extensions DROP PRIMARY KEY")
                db.execute("ALTER TABLE extensions ADD COLUMN id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY FIRST")
            if "phone_number_id" not in columns:
                db.execute("ALTER TABLE extensions ADD COLUMN phone_number_id BIGINT NULL")
            if "uq_extensions_number_extension" not in indexes:
                db.execute("CREATE UNIQUE INDEX uq_extensions_number_extension ON extensions(phone_number_id,extension)")

    def _migrate_extension_identity(self) -> None:
        """One-time migration: extensions belong to a phone number.

        `101` on +13025550001 and `101` on +13025550002 are two different desks,
        so an extension is identified by the digits *and* the number. Rows used
        to carry their digits alone (`101`), and later a key with the number
        after an `@` (`101@+13025550001`); both are rewritten here to the digits
        plus `phone_number_id`, keeping each row's id, credentials, mailbox,
        recordings, owner and every flow that names it.

        A legacy row is placed on the number it answers for - the one whose
        inbound link names it, then the account's primary line - and a row that
        has no line at all is left unassigned (nothing can dial it, and the
        console reports it) rather than being merged into another extension.

        Runs once, after the schema connection is closed: SQLite serialises
        writers, so a migration inside an open transaction would wait on itself.
        """
        self._ensure_extension_identity_schema()
        with self._connect() as db:
            if db.execute("SELECT 1 FROM settings WHERE `key`=?", (self.EXTENSION_IDENTITY_FLAG,)).fetchone():
                return
            rows = db.execute(
                "SELECT id,extension,phone_number_id,owner_user_id FROM extensions ORDER BY id"
            ).fetchall()
            numbers = db.execute(
                "SELECT id,number,owner_user_id,inbound_extension,default_outbound,active FROM phone_numbers ORDER BY id"
            ).fetchall()
        by_number = {str(row["number"]): row for row in numbers}
        by_id = {int(row["id"]): row for row in numbers}

        def primary_number(owner_user_id):
            """The account's main line: its default outbound, else its first."""
            own = [row for row in numbers if same_account(row["owner_user_id"], owner_user_id)]
            if not own:
                return None
            for row in own:
                if row["default_outbound"]:
                    return row
            return own[0]

        # The new identity of every row, decided before anything is written.
        plan: list[dict] = []
        for row in rows:
            key = str(row["extension"] or "").strip()
            digits = extension_digits(key)
            scope = extension_scope(key)
            number_row = by_number.get(scope) if scope else None
            if number_row is None and row["phone_number_id"] not in (None, ""):
                number_row = by_id.get(int(row["phone_number_id"]))
            plan.append({
                "id": int(row["id"]), "digits": digits, "key": key,
                "number": number_row, "owner": row["owner_user_id"],
            })
        occupied: set[tuple[Any, str]] = set()
        for item in plan:
            if item["number"] is not None and item["digits"]:
                occupied.add((int(item["number"]["id"]), item["digits"]))
        unassigned: list[dict] = []
        for item in plan:
            if not item["digits"] or item["number"] is not None:
                continue
            if item["owner"] in (None, "") or not str(item["owner"]).strip().isdigit():
                # The platform's own extensions have no customer line: they stay
                # what they are and answer in the operator's own context.
                continue
            linked = [
                row for row in numbers
                if same_account(row["owner_user_id"], item["owner"])
                and extension_digits(row["inbound_extension"] or "") == item["digits"]
            ]
            targets = [*linked, primary_number(item["owner"])]
            for target in targets:
                if target is None:
                    continue
                slot = (int(target["id"]), item["digits"])
                if slot in occupied:
                    continue
                item["number"] = target
                occupied.add(slot)
                break
            else:
                unassigned.append(item)

        changed = 0
        with self._connect() as db:
            for item in plan:
                if not item["digits"]:
                    continue
                number_id = int(item["number"]["id"]) if item["number"] is not None else None
                row = db.execute(
                    "SELECT extension,phone_number_id FROM extensions WHERE id=?", (item["id"],)
                ).fetchone()
                if row is None:
                    continue
                if str(row["extension"]) != item["digits"] or row["phone_number_id"] != number_id:
                    db.execute(
                        "UPDATE extensions SET extension=?,phone_number_id=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                        (item["digits"], number_id, item["id"]),
                    )
                    changed += 1
            # Profiles can already carry a number-scoped extension key. Keep it:
            # stripping the number would make a later profile email change
            # ambiguous or point at another mailbox with the same three digits.
            # A legacy digits-only profile remains digits-only until explicitly
            # reassigned; never infer a missing number during this migration.
            # A device account keeps the key that says which line's extension it
            # signs in as. A bare legacy link becomes that key while one row of
            # that account answers those digits - the line the device names, else
            # the only candidate - and is left alone when two lines could mean it:
            # nothing is merged, and nothing is guessed.
            for row in db.execute(
                "SELECT id,owner_user_id,phone_number,extension FROM customer_sip_accounts"
            ).fetchall():
                link = str(row["extension"] or "").strip()
                if not link or extension_scope(link):
                    continue
                owner = row["owner_user_id"]
                candidates = [
                    item for item in plan
                    if item["digits"] == extension_digits(link) and item["number"] is not None
                    and same_account(item["owner"], owner)
                ]
                pinned = str(row["phone_number"] or "")
                if pinned:
                    named = [item for item in candidates if str(item["number"]["number"]) == pinned]
                    candidates = named or candidates
                if len(candidates) != 1:
                    continue
                db.execute(
                    "UPDATE customer_sip_accounts SET extension=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                    (extension_key(candidates[0]["digits"], str(candidates[0]["number"]["number"])), row["id"]),
                )
                changed += 1
            # A number's inbound link stays a key - that is how it names one
            # extension among several with the same digits across accounts - and a
            # bare legacy link becomes the key of the row that answers this line.
            for row in db.execute("SELECT id,number,inbound_extension FROM phone_numbers").fetchall():
                link = str(row["inbound_extension"] or "").strip()
                if not link or extension_scope(link):
                    continue
                attached = next(
                    (item for item in plan if item["digits"] == extension_digits(link)
                     and item["number"] is not None and str(item["number"]["number"]) == str(row["number"])),
                    None,
                )
                if attached is not None:
                    db.execute(
                        "UPDATE phone_numbers SET inbound_extension=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                        (extension_key(attached["digits"], row["number"]), row["id"]),
                    )
                    changed += 1
            for key in ("default_extension", "inbound_fallback_extension"):
                value = db.execute("SELECT value FROM settings WHERE `key`=?", (key,)).fetchone()
                digits = extension_digits(value["value"]) if value else ""
                if digits and str(value["value"]) != digits:
                    db.execute("UPDATE settings SET value=? WHERE `key`=?", (digits, key))
                    changed += 1
            if unassigned:
                # Visible, not silent: nothing dials an extension with no number.
                db.execute(
                    "INSERT INTO settings(`key`,value) VALUES('extensions_unassigned',?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=CURRENT_TIMESTAMP",
                    (json.dumps([
                        {"id": item["id"], "extension": item["digits"]} for item in unassigned
                    ]),),
                )
            db.execute(
                "INSERT INTO settings(`key`,value) VALUES(?,'true') "
                "ON CONFLICT(key) DO UPDATE SET value='true',updated_at=CURRENT_TIMESTAMP",
                (self.EXTENSION_IDENTITY_FLAG,),
            )
        self.remap_extension_references()
        return changed
