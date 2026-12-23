""" Public pages, sign-in and signup. """
from __future__ import annotations

import secrets

from pathlib import Path
from flask import Response, current_app, jsonify, request, session, send_from_directory

from .admin_helpers import INPUT_DB_ERRORS
from .accounts import create_customer

def register_pages_routes(ctx):
    @ctx.app.get("/admin-assets/<path:filename>")
    def admin_asset(filename):
        if filename not in {"admin.css", "admin.js"}:
            return jsonify({"error": "not found"}), 404
        return send_from_directory(ctx.web_dir, filename, max_age=0)

    @ctx.app.get("/")
    def landing_page(): return send_from_directory(ctx.web_dir, "index.html")

    @ctx.app.post("/signup")
    def public_signup():
        if ctx.login_rate_limited():
            return jsonify({"error": "too many signup attempts; try again later"}), 429
        try:
            data = request.get_json(silent=True) or {}
            from .accounts import create_customer
            user_id = create_customer(ctx.store, data)
            ctx.store.add_activity(user_id, user_id, "customer.signup", "customer", user_id, f"{data['company_name']} account created")
            ctx.store.add_notification(user_id, "welcome", "Welcome to EIP Telephony", "Request a phone number to begin configuring your telephony environment.")
            return jsonify({"ok": True, "user_id": user_id, "message": "Account created. Sign in to continue."}), 201
        except INPUT_DB_ERRORS as exc:
            return jsonify({"error": str(exc)}), 400

    @ctx.app.get("/login")
    @ctx.app.get("/admin/login")
    def admin_login_page(): return send_from_directory(ctx.web_dir, "admin-login.html")

    @ctx.app.get("/console-check")
    @ctx.login_required
    def console_check_page():
        """A layout self-check that runs in the browser that uses the console.

        The automated harnesses run in jsdom, which has no layout engine, so the
        geometry of the customer workspace drawer - what stays still, what
        scrolls, what pins - can only be measured where it is really rendered.
        The page reads positions and sizes and shows nothing about any customer.
        """
        return send_from_directory(ctx.web_dir, "console-check.html")

    @ctx.app.get("/documentation")
    def documentation_page():
        """The setup, API and webhook reference, linked from the public landing page.

        Public on purpose: a developer deciding whether to sign up reads the API
        before they have an account. The page holds no customer data; the only
        things rendered into it are the service addresses an administrator
        configured, which a device needs to register anyway, so every example
        names this deployment rather than a placeholder.
        """
        page_file = Path(ctx.web_dir) / "documentation.html"
        page = page_file.read_text(encoding="utf-8")
        service = ctx.store.service_address(request.host.split(":")[0] if request.host else "")
        api_base = service["api_base"] or str(request.host_url).rstrip("/")
        sip_host = service["sip"] or (request.host or "")
        page = page.replace("{{API_BASE}}", api_base).replace("{{SIP_HOST}}", sip_host)
        return Response(page, mimetype="text/html")

    @ctx.app.post("/login")
    @ctx.app.post("/admin/login")
    def admin_login():
        # This endpoint is consumed by JavaScript and must always return JSON.
        # Redirecting an existing session to /admin makes fetch follow the
        # redirect and then attempt to parse the HTML console as JSON.
        if session.get("admin_user_id"):
            return jsonify({"ok": True, "already_authenticated": True})
        if ctx.login_rate_limited():
            return jsonify({"error": "too many login attempts"}), 429
        data = request.get_json(silent=True) or request.form
        if not hasattr(data, "get"):
            return jsonify({"error": "JSON object required"}), 400
        try:
            user = ctx.store.authenticate(str(data.get("username", "")), str(data.get("password", "")))
        except Exception:
            current_app.logger.exception("Administrator login database lookup failed")
            return jsonify({"error": "Login service unavailable; check the database connection"}), 503
        if not user:
            return jsonify({"error": "invalid username or password"}), 401
        session.clear()
        session["admin_user_id"] = user["id"]
        session["admin_username"] = user["username"]
        session["admin_role"] = user["role"]
        session["admin_email"] = user["email"]
        session["admin_extension"] = user["extension"]
        session["csrf_token"] = secrets.token_urlsafe(32)
        return jsonify({"ok": True})

    @ctx.app.post("/admin/logout")
    @ctx.login_required
    def admin_logout(): session.clear(); return jsonify({"ok": True})

    @ctx.app.get("/admin")
    @ctx.login_required
    def admin_page(): return send_from_directory(ctx.web_dir, "admin.html")
