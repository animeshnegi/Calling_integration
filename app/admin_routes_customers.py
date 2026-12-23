""" Customers, requests and SIP accounts. """
from __future__ import annotations

from flask import current_app, jsonify, request, session

from .admin_helpers import device_registration, extension_registration
from .accounts import update_user_as_admin

def register_customers_routes(ctx):
    @ctx.app.get("/admin/api/customers/<int:customer_id>")
    @ctx.admin_required
    def admin_customer_detail(customer_id):
        customer = ctx.store.get_user(customer_id)
        if not customer or customer["role"] != "user":
            return jsonify({"error": "customer not found"}), 404
        extensions = ctx.store.list_extensions(customer_id)
        numbers = ctx.store.list_numbers(customer_id)
        calls, total = current_app.extensions["telephony_service"].store.search(extensions=[row["key"] for row in extensions], limit=20)
        return jsonify({
            "customer": next((row for row in ctx.store.list_users() if row["id"] == customer_id), customer),
            "extensions": extensions, "numbers": numbers, "sip_accounts": ctx.store.list_sip_accounts(customer_id),
            # Which of those extensions the platform generated first: the
            # workspace marks it the customer's primary device.
            "primary_extension": ctx.store.primary_extension(customer_id),
            "invoices": ctx.store.list_invoices(customer_id), "requests": ctx.store.list_requests(customer_id),
            "activity": ctx.store.list_activity(customer_id), "calls": [call.to_dict() for call in calls], "call_total": total,
            # The workspace routing tab manages this customer's flows, so it needs
            # the same three targets the customer sees: numbers, extensions, groups.
            "call_routes": ctx.store.list_call_routes(customer_id),
            "routing_flows": ctx.store.list_routing_flows(customer_id),
            "groups": ctx.store.list_groups(customer_id),
        })

    @ctx.app.post("/admin/api/requests")
    @ctx.login_required
    def customer_create_request():
        try:
            data = request.get_json(silent=True) or {}
            request_id = ctx.store.create_request(int(session["admin_user_id"]), str(data.get("request_type", "number")), str(data.get("details", "")))
            return jsonify({"ok": True, "request_id": request_id}), 201
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    @ctx.app.post("/admin/api/requests/<int:request_id>/resolve")
    @ctx.admin_required
    def admin_resolve_request(request_id):
        try:
            data = request.get_json(silent=True) or {}
            ctx.store.resolve_request(request_id, str(data.get("status", "")), str(data.get("admin_note", "")), int(session["admin_user_id"]))
            return jsonify({"ok": True})
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    @ctx.app.post("/admin/api/sip-accounts")
    @ctx.admin_required
    def admin_save_sip_account():
        try:
            data = request.get_json(silent=True) or {}
            owner = int(data.get("owner_user_id"))
            account_id = ctx.store.save_sip_account(data, owner)
            ctx.store.add_activity(owner, int(session["admin_user_id"]), "sip.saved", "sip_account", account_id, f"SIP account {data.get('label') or data.get('sip_username')} configured")
            ctx.store.add_notification(owner, "sip", "SIP credentials available", "A SIP account has been configured for your organization.")
            ctx.apply_change()
            return jsonify({"ok": True, "sip_account_id": account_id})
        except (ValueError, TypeError) as exc:
            return jsonify({"error": str(exc)}), 400

    @ctx.app.delete("/admin/api/sip-accounts/<int:account_id>")
    @ctx.admin_required
    def admin_delete_sip_account(account_id):
        try:
            ctx.store.delete_sip_account(account_id)
            ctx.apply_change()
            return jsonify({"ok": True})
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 404

    @ctx.app.get("/admin/api/device-status")
    @ctx.login_required
    def admin_device_status():
        # Use the same session-derived identity as the other endpoints: an
        # administrator sees every device, a customer only their own.
        is_admin = session.get("admin_role") == "admin"
        owner = None if is_admin else int(session["admin_user_id"])
        accounts = ctx.store.list_sip_accounts(owner)
        live = current_app.extensions["telephony_service"].endpoint_states()
        extensions = ctx.store.list_extensions(owner)
        return jsonify({
            "devices": [
                {"id": row["id"], "registration_status": device_registration(row, live) if live else row["registration_status"]}
                for row in accounts
            ],
            # The extensions a customer actually signs in with - most phones
            # register as the extension itself rather than as a device account.
            "extensions": [
                {"extension": row["key"], "registration_status": extension_registration(row, live, accounts)}
                for row in extensions if live
            ],
        })

    @ctx.app.get("/admin/api/sip-accounts/<int:account_id>/credentials")
    @ctx.login_required
    def sip_account_credentials(account_id):
        owner = None if session.get("admin_role") == "admin" else int(session["admin_user_id"])
        rows = ctx.store.list_sip_accounts(owner, include_password=True)
        account = next((row for row in rows if row["id"] == account_id), None)
        if not account:
            return jsonify({"error": "SIP account not found"}), 404
        return jsonify({"sip_account": account})

    @ctx.app.post("/admin/api/users")
    @ctx.admin_required
    def admin_save_user():
        try:
            data = request.get_json(silent=True) or {}
            data.update({"role": "user", "extension": ""})
            user_id = update_user_as_admin(ctx.store, data, int(session["admin_user_id"]))
            return jsonify({"ok": True, "user_id": user_id})
        except (ValueError, TypeError) as exc:
            return jsonify({"error": str(exc)}), 400

    @ctx.app.post("/admin/api/platformadmins")
    @ctx.admin_required
    def admin_save_platform_admin():
        try:
            data = request.get_json(silent=True) or {}
            data.update({"role": "admin", "extension": "", "active": True})
            user_id = update_user_as_admin(ctx.store, data, int(session["admin_user_id"]))
            return jsonify({"ok": True, "user_id": user_id}), 201
        except (ValueError, TypeError) as exc:
            return jsonify({"error": str(exc)}), 400

    @ctx.app.delete("/admin/api/users/<int:user_id>")
    @ctx.admin_required
    def admin_delete_user(user_id):
        try:
            ctx.store.delete_user(user_id, int(session["admin_user_id"]))
            return jsonify({"ok": True})
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
