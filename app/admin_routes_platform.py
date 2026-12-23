""" Platform settings, API keys, billing, email and profile. """
from __future__ import annotations

import re
import sqlite3

from pymysql.err import IntegrityError as MySQLIntegrityError
from flask import current_app, jsonify, request, session


def register_platform_routes(ctx):
    @ctx.app.post("/admin/api/settings")
    @ctx.admin_required
    def admin_settings():
        try:
            data = request.get_json(silent=True) or {}
            if not isinstance(data, dict): raise ValueError("JSON object required")
            allowed = {
                "recording_enabled", "recording_format", "recording_retention_days", "recording_announcement",
                "recording_announcement_media", "recording_beep", "recording_max_duration_seconds",
                "default_extension", "inbound_fallback_extension", "webrtc_enabled",
                "service_host", "service_web_host", "service_sip_port", "sip_auth_digest",
                "ice_servers",
            }
            ctx.store.set_settings({k: data[k] for k in data if k in allowed})
            # A saved address that will not render is not a reason to refuse
            # the save - DNS can come up after it is entered - but the console
            # is told exactly why the running configuration did not change.
            warning = ctx.apply_change()
            return jsonify({"ok": True, **({"warning": warning} if warning else {})})
        except (ValueError, TypeError) as exc: return jsonify({"error": str(exc)}), 400

    @ctx.app.post("/admin/api/notifications/read-all")
    @ctx.login_required
    def read_all_customer_notifications():
        ctx.store.mark_all_notifications_read(int(session["admin_user_id"]))
        return jsonify({"ok": True})

    @ctx.app.post("/admin/api/notifications/<int:notification_id>/read")
    @ctx.login_required
    def read_customer_notification(notification_id):
        try:
            ctx.store.mark_notification_read(notification_id, int(session["admin_user_id"]))
            return jsonify({"ok": True})
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 404

    @ctx.app.post("/admin/api/api-keys")
    @ctx.login_required
    def admin_create_api_key():
        if session.get("admin_role") == "admin":
            return jsonify({"error": "API keys are created by the customer who owns them"}), 403
        try:
            data = request.get_json(silent=True) or {}
            owner = int(session["admin_user_id"])
            key_id, token = ctx.store.create_api_key(str(data.get("name", "")), str(data.get("scopes", "*")), owner)
            ctx.store.add_activity(owner, int(session["admin_user_id"]), "api_key.created", "api_key", key_id, f"API key {data.get('name')} generated")
            return jsonify({"ok": True, "key_id": key_id, "token": token}), 201
        except (ValueError, sqlite3.IntegrityError, MySQLIntegrityError) as exc:
            return jsonify({"error": str(exc)}), 400

    @ctx.app.post("/admin/api/api-keys/<int:key_id>")
    @ctx.login_required
    def admin_update_api_key(key_id):
        try:
            data = request.get_json(silent=True) or {}
            owner = None if session.get("admin_role") == "admin" else int(session["admin_user_id"])
            ctx.store.update_api_key(key_id, data, owner)
            key = next((row for row in ctx.store.list_api_keys(owner_user_id=owner) if row["id"] == key_id), None)
            if key:
                ctx.store.add_activity(key["owner_user_id"], int(session["admin_user_id"]), "api_key.updated",
                                   "api_key", key_id, f"API key {key['name']} updated")
            return jsonify({"ok": True})
        except (ValueError, TypeError) as exc:
            return jsonify({"error": str(exc)}), 400

    @ctx.app.delete("/admin/api/api-keys/<int:key_id>")
    @ctx.login_required
    def admin_revoke_api_key(key_id):
        try:
            owner = None if session.get("admin_role") == "admin" else int(session["admin_user_id"])
            ctx.store.revoke_api_key(key_id, owner)
            return jsonify({"ok": True})
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 404

    @ctx.app.post("/admin/api/invoices/<int:invoice_id>/status")
    @ctx.admin_required
    def admin_invoice_status(invoice_id):
        try:
            ctx.store.set_invoice_status(invoice_id, str((request.get_json(silent=True) or {}).get("status", "")))
            return jsonify({"ok": True})
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    @ctx.app.post("/admin/api/invoices")
    @ctx.admin_required
    def admin_create_invoice():
        try:
            data = request.get_json(silent=True) or {}
            invoice_id = ctx.store.create_invoice(
                int(data.get("user_id")), str(data.get("number", "")),
                str(data.get("period_start", "")), str(data.get("period_end", "")),
                int(data.get("amount_cents", 500)), str(data.get("due_at", "")),
            )
            return jsonify({"ok": True, "invoice_id": invoice_id}), 201
        except (ValueError, TypeError) as exc:
            return jsonify({"error": str(exc)}), 400

    @ctx.app.post("/admin/api/email-config")
    @ctx.admin_required
    def admin_email_config():
        try:
            ctx.store.save_email_config(request.get_json(silent=True) or {})
            return jsonify({"ok": True, "email_config": ctx.store.get_email_config()})
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    @ctx.app.get("/admin/api/sms-config")
    @ctx.admin_required
    def admin_sms_config_get():
        return jsonify({"sms_config": ctx.store.get_sms_config()})

    @ctx.app.post("/admin/api/sms-config")
    @ctx.admin_required
    def admin_sms_config():
        try:
            ctx.store.save_sms_config(request.get_json(silent=True) or {})
            return jsonify({"ok": True, "sms_config": ctx.store.get_sms_config()})
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    @ctx.app.post("/admin/api/sms/send")
    @ctx.login_required
    def admin_sms_send():
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({"error": "JSON object required"}), 400
        if session.get("admin_role") == "admin":
            owner = int(data["owner_user_id"]) if str(data.get("owner_user_id", "")).isdigit() else None
            if owner is None:
                return jsonify({"error": "owner_user_id is required for admin sends"}), 400
        else:
            owner = int(session["admin_user_id"])
        sms = getattr(current_app.extensions.get("telephony_service", None), "sms_service", None)
        if sms is None:
            return jsonify({"error": "sms is not available"}), 503
        try:
            payload = sms.send(to=data.get("to"), from_number=data.get("from"),
                               body=data.get("body"), owner_user_id=owner)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except RuntimeError as exc:
            return jsonify({"error": str(exc)}), 502
        return jsonify({"ok": True, "sid": payload.get("sid"), "status": payload.get("status")}), 201

    @ctx.app.get("/admin/api/sms/messages")
    @ctx.login_required
    def admin_sms_messages():
        if session.get("admin_role") == "admin":
            owner = int(request.args.get("owner_user_id")) if str(request.args.get("owner_user_id", "")).isdigit() else None
        else:
            owner = int(session["admin_user_id"])
        try:
            limit = min(200, max(1, int(request.args.get("limit", "50"))))
        except ValueError:
            return jsonify({"error": "invalid limit"}), 400
        return jsonify({"messages": ctx.store.list_sms_messages(owner, limit=limit), "limit": limit})

    @ctx.app.post("/admin/api/email-config/test")
    @ctx.admin_required
    def admin_email_test():
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({"error": "Email test must be an object"}), 400
        email = str(data.get("email", "")).strip()
        if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
            return jsonify({"error": "Valid test email required"}), 400
        success, error = current_app.extensions["voicemail_notifier"].send_test(email)
        # The console asks for a completed test result rather than an upstream
        # 502: some reverse proxies replace 5xx JSON with a generic HTML page.
        # Keep the original 502 contract for older clients that do not opt in.
        status = 200 if success or data.get("result_only") is True else 502
        return jsonify({"ok": success, "error": error}), status

    @ctx.app.post("/admin/api/profile/recording")
    @ctx.login_required
    def admin_profile_recording():
        data = request.get_json(silent=True) or {}
        extension = str(data.get("extension") or session.get("admin_extension") or "")
        if session.get("admin_role") != "admin":
            owner = int(session["admin_user_id"])
            owned = ctx.store.list_extensions(owner)
            if not extension and len(owned) == 1:
                extension = owned[0]["key"]
            if not extension and len(owned) > 1:
                return jsonify({
                    "error": "Name the extension whose recording you want to change - "
                             "this account has more than one"
                }), 400
            if extension.isdigit():
                if len([row for row in owned if row["digits"] == extension]) > 1:
                    return jsonify({
                        "error": f"{extension} is on more than one of your numbers - name the phone number as well"
                    }), 400
                extension = ctx.store.extension_key_for_digits(extension, owner)
            if not any(row["key"] == extension for row in owned):
                return jsonify({"error": "Extension not found"}), 404
        if not extension:
            return jsonify({"error": "Choose an extension"}), 400
        try:
            enabled = bool(data.get("enabled", False))
            ctx.store.set_extension_recording(extension, enabled)
            return jsonify({"ok": True, "enabled": enabled})
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    @ctx.app.post("/admin/api/profile/email")
    @ctx.login_required
    def admin_profile_email():
        try:
            email = str((request.get_json(silent=True) or {}).get("email", ""))
            ctx.store.update_user_email(int(session["admin_user_id"]), email)
            session["admin_email"] = email.strip().lower()
            return jsonify({"ok": True})
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    @ctx.app.post("/admin/api/password")
    @ctx.login_required
    def admin_password():
        password = str((request.get_json(silent=True) or {}).get("password", ""))
        if len(password) < 14 or len(password) > 256: return jsonify({"error": "Password must be between 14 and 256 characters"}), 400
        ctx.store.set_admin_password(int(session["admin_user_id"]), password)
        return jsonify({"ok": True})
