"""Shared request context for the admin routes.

Owns the store, the web directory, the no-stale-UI cache hook and the
decorators/helpers every route module uses (session + CSRF auth, admin
gate, login rate limiting, flow ownership, telephony re-render).
"""

from __future__ import annotations

import secrets
from functools import wraps
from pathlib import Path

from flask import current_app, jsonify, redirect, request, session

_LOGIN_WINDOW = 15 * 60
_LOGIN_LIMIT = 8


class AdminContext:
    def __init__(self, app, config, store, on_telephony_change=None):
        self.app = app
        self.config = config
        self.store = store
        self.on_telephony_change = on_telephony_change
        self.web_dir = str(Path(app.root_path).parent / "web")
        self._register_no_stale_hook()

    def _register_no_stale_hook(self):
        @self.app.after_request
        def no_stale_admin_ui_after_image_upgrade(response):
            # An old cached admin.js can still reference removed API-key fields and
            # produce misleading save errors after an image-only deployment. Admin
            # pages, assets and API state must be fetched from the running image.
            if (request.path.startswith("/admin") or request.path in {"/login", "/console-check"}):
                response.headers["Cache-Control"] = "no-store"
                response.headers["Pragma"] = "no-cache"
                response.headers["Expires"] = "0"
            return response

    def flow_owner(self, data: dict, target_type: str, target: str, phone_number: str = "") -> int:
        """Whose call flow a request is about.

        A customer session is always that customer. An administrator session
        names the customer through the flow's own target - the number, extension
        or group decides - and falls back to the customer selected in the
        workspace, so a flow can never be written across customers."""
        if session.get("admin_role") != "admin":
            return int(session["admin_user_id"])
        if target_type == "number":
            number = str(phone_number or target or "").strip()
            owner = next((row["owner_user_id"] for row in self.store.list_numbers() if row["number"] == number), None)
        elif target_type == "extension":
            # The console speaks the digits a customer reads; the row is stored
            # under its key. A bare `901` still names the row that has no number of
            # its own.
            wanted = str(target)
            owner = next((row["owner_user_id"] for row in self.store.list_extensions() if str(row["key"]) == wanted), None)
            if owner is None and wanted.isdigit():
                # The digits name one extension while one of the account's rows
                # carries them; where several do, the caller has to name the
                # phone number as well.
                key = self.store.extension_key_for_digits(wanted)
                owner = next((row["owner_user_id"] for row in self.store.list_extensions() if str(row["key"]) == key), None)
        else:
            group = self.store.get_group(target)
            owner = group["owner_user_id"] if group else None
        if owner:
            return int(owner)
        chosen = data.get("owner_user_id")
        if str(chosen or "").strip().isdigit():
            return int(chosen)
        raise ValueError("Choose the customer this call flow belongs to")

    def apply_change(self) -> str:
        """Re-render the Asterisk configuration; return why it did not apply.

        A change is saved even when the render fails - a platform that cannot
        reach Asterisk must not refuse a customer - but the failure is never
        silent: it is logged, and the route that knows the caller can pass the
        reason back to the console.
        """
        if self.on_telephony_change:
            try:
                self.on_telephony_change()
            except Exception as exc:
                self.app.logger.exception("Failed to apply telephony configuration change")
                return str(exc) or exc.__class__.__name__
        return ""

    def login_required(self, fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            if not session.get("admin_user_id"):
                if request.path.startswith("/admin/api/"):
                    return jsonify({"error": "authentication required"}), 401
                return redirect("/login")
            user = self.store.get_user(int(session["admin_user_id"]))
            if not user or not user["active"]:
                session.clear()
                if request.path.startswith("/admin/api/"):
                    return jsonify({"error": "account disabled"}), 401
                return redirect("/login")
            session["admin_username"], session["admin_email"] = user["username"], user["email"]
            session["admin_extension"], session["admin_role"] = user["extension"], user["role"]
            if request.method not in {"GET", "HEAD", "OPTIONS"}:
                token = request.headers.get("X-CSRF-Token", "")
                expected = session.get("csrf_token", "")
                if not expected or not token or not secrets.compare_digest(token, expected):
                    return jsonify({"error": "csrf validation failed"}), 403
            return fn(*args, **kwargs)
        return wrapped

    def admin_required(self, fn):
        @self.login_required
        @wraps(fn)
        def wrapped(*args, **kwargs):
            if session.get("admin_role") != "admin":
                return jsonify({"error": "administrator permission required"}), 403
            return fn(*args, **kwargs)
        return wrapped

    def login_rate_limited(self):
        data = request.get_json(silent=True) or request.form
        username = str(data.get("username", "")).strip().lower()[:80] if hasattr(data, "get") else ""
        limiter = current_app.extensions["rate_limiter"]
        ip_limited = limiter.limited(f"login:ip:{request.remote_addr or 'unknown'}", _LOGIN_LIMIT, _LOGIN_WINDOW)
        if ip_limited:
            return True
        return bool(username) and limiter.limited(f"login:user:{username}", _LOGIN_LIMIT, _LOGIN_WINDOW)

