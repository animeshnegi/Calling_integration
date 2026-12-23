""" CRM webhook endpoints. """
from __future__ import annotations

from flask import current_app, jsonify, request, session

from .admin_helpers import INPUT_DB_ERRORS

def register_webhooks_routes(ctx):
    @ctx.app.post("/admin/api/webhooks")
    @ctx.login_required
    def admin_webhook():
        """Customers create their endpoints; an administrator manages the ones that
        exist - including editing them - because a broken endpoint is a call he
        cannot deliver."""
        try:
            data = request.get_json(silent=True) or {}
            if session.get("admin_role") == "admin":
                given = str(data.get("id") or "").strip()
                existing = next((row for row in ctx.store.list_webhooks() if str(row["id"]) == given), None) if given else None
                if not existing:
                    return jsonify({"error": "webhooks are created by the customer who owns them"}), 403
                # The endpoint's own owner decides the record; the request cannot
                # move a customer's endpoint to somebody else.
                result = ctx.store.save_webhook({**data, "id": existing["id"]}, existing["owner_user_id"])
                return jsonify({"ok": True, "webhook_id": result})
            owner = int(session["admin_user_id"])
            result = ctx.store.save_webhook(data, owner)
            return jsonify({"ok": True, "webhook_id": result})
        except INPUT_DB_ERRORS as exc:
            return jsonify({"error": str(exc)}), 400

    @ctx.app.delete("/admin/api/webhooks/<int:webhook_id>")
    @ctx.login_required
    def admin_delete_webhook(webhook_id):
        try:
            owner = None if session.get("admin_role") == "admin" else int(session["admin_user_id"])
            ctx.store.delete_webhook(webhook_id, owner)
            return jsonify({"ok": True})
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 404

    @ctx.app.post("/admin/api/webhooks/<int:webhook_id>/test")
    @ctx.login_required
    def admin_test_webhook(webhook_id):
        owner = None if session.get("admin_role") == "admin" else int(session["admin_user_id"])
        if owner is not None and not any(row["id"] == webhook_id for row in ctx.store.list_webhooks(owner_user_id=owner)):
            return jsonify({"error": "webhook not found"}), 404
        service = current_app.extensions["telephony_service"]
        result = service.test_webhook(webhook_id)
        status = 200 if result.get("ok") else (404 if result.get("error") == "webhook not found" else 502)
        return jsonify(result), status
