""" Phone numbers and SIP providers. """
from __future__ import annotations

from flask import current_app, jsonify, request, session

from .admin_helpers import extension_registration

def register_numbers_routes(ctx):
    @ctx.app.post("/admin/api/numbers")
    @ctx.admin_required
    def admin_number():
        try:
            data = request.get_json(silent=True) or {}
            owner = int(data["owner_user_id"]) if str(data.get("owner_user_id", "")).isdigit() else None
            inbound = str(data.get("inbound_extension", "")).strip()
            auto = "auto" in {inbound.lower(), str(data.get("auto_provision", "")).lower()} or bool(data.get("auto_provision"))
            if auto:
                # Auto-provisioning builds the line for a customer; without one
                # it would silently store an unlinked number that rings nobody.
                if not owner:
                    raise ValueError("Auto-provisioning needs a customer account: choose who owns this number, or pick an extension explicitly")
                # Assign first, then provision: a carrier or format problem must
                # not leave a half-built line behind.
                data = {**data, "inbound_extension": "", "default_outbound": False}
            result = ctx.store.save_number(data)
            provisioned = None
            if auto and owner:
                provisioned = ctx.store.provision_number(owner, result, str(data.get("description", "")), int(session["admin_user_id"]))
                ctx.store.add_notification(
                    owner, "number", "Phone line ready",
                    f"{result} is live on extension {provisioned['extension']}. SIP credentials and default call flows were created for you.",
                )
            if owner and not provisioned:
                ctx.store.add_activity(owner, int(session["admin_user_id"]), "number.assigned", "phone_number", result, f"Number {result} assigned")
                ctx.store.add_notification(owner, "number", "Phone number assigned", f"{result} is now available in your account.")
            ctx.apply_change(); return jsonify({"ok": True, "number": result, "provisioned": provisioned})
        except (ValueError, TypeError) as exc: return jsonify({"error": str(exc)}), 400

    @ctx.app.get("/admin/api/numbers/<path:number>/extensions")
    @ctx.login_required
    def admin_number_extensions(number):
        """Every extension that belongs to one phone number, in dialling order.

        The list is the number's own set and nothing else: another line of the
        same customer has its own 101, and this is what the console draws beside
        one number.
        """
        is_admin = session.get("admin_role") == "admin"
        owner = None if is_admin else int(session["admin_user_id"])
        line = ctx.store.extension_number_row(number)
        if line is None:
            return jsonify({"error": "Phone number not found"}), 404
        if not is_admin and line["owner_user_id"] not in (None, owner):
            return jsonify({"error": "Phone number not found"}), 404
        number_owner = line["owner_user_id"] if is_admin else owner
        rows = ctx.store.extensions_on_number(number_owner, number)
        live = current_app.extensions["telephony_service"].endpoint_states()
        accounts = ctx.store.list_sip_accounts(number_owner)
        for row in rows:
            if live:
                row["registration_status"] = extension_registration(row, live, accounts)
        return jsonify({
            "number": number,
            "inbound_extension": str(line["inbound_extension"] or ""),
            "owner_user_id": line["owner_user_id"],
            "extensions": rows,
        })

    @ctx.app.post("/admin/api/numbers/<path:number>/extensions")
    @ctx.login_required
    def admin_add_number_extension(number):
        """Add the next extension to one phone number.

        Every number's set starts at 101 and goes on from there, so this is the
        console's "Add extension" on a line: the next free number on this very
        number, with credentials and a default flow.
        """
        try:
            data = request.get_json(silent=True) or {}
            is_admin = session.get("admin_role") == "admin"
            owner = int(session["admin_user_id"]) if not is_admin else None
            if is_admin and str(data.get("owner_user_id", "")).isdigit():
                owner = int(data["owner_user_id"])
            if owner is None:
                owner = ctx.store.get_number_owner(number)
            if not is_admin and owner is not None and owner != int(session["admin_user_id"]):
                raise ValueError("Number is not assigned to your account")
            result = ctx.store.add_extension_to_number(number, owner, data)
            ctx.store.sync_primary_flows(owner, result["extension"])
            ctx.store.sync_auto_ivr(owner)
            ctx.store.add_activity(
                owner, int(session["admin_user_id"]), "extension.provisioned", "extension", result["extension"],
                f"Extension {result['digits']} added to {number} with SIP credentials and a default call flow",
            )
            ctx.apply_change()
            return jsonify({
                "ok": True, "extension": result["key"], "key": result["key"], "digits": result["digits"],
                "number": result["number"], "created": True,
                "credentials": ctx.store.reveal_extension_credentials(result["key"], owner),
            })
        except (ValueError, TypeError) as exc:
            return jsonify({"error": str(exc)}), 400

    @ctx.app.delete("/admin/api/numbers/<path:number>")
    @ctx.admin_required
    def admin_delete_number(number):
        try:
            ctx.store.delete_number(number); ctx.apply_change(); return jsonify({"ok": True})
        except ValueError as exc: return jsonify({"error": str(exc)}), 400

    @ctx.app.post("/admin/api/providers")
    @ctx.admin_required
    def admin_provider():
        try:
            result = ctx.store.save_provider(request.get_json(silent=True) or {})
            ctx.apply_change(); return jsonify({"ok": True, "provider": result})
        except (ValueError, TypeError) as exc: return jsonify({"error": str(exc)}), 400

    @ctx.app.delete("/admin/api/providers/<int:provider_id>")
    @ctx.admin_required
    def admin_delete_provider(provider_id):
        try:
            ctx.store.delete_provider(provider_id); ctx.apply_change(); return jsonify({"ok": True})
        except ValueError as exc: return jsonify({"error": str(exc)}), 400

    @ctx.app.post("/admin/api/numbers/<path:number>/discontinue")
    @ctx.login_required
    def customer_discontinue_number(number):
        if session.get("admin_role") == "admin":
            return jsonify({"error": "Set the discontinuation date while editing the number"}), 400
        try:
            end_date = ctx.store.request_number_discontinuation(number, int(session["admin_user_id"]))
            ctx.apply_change()
            return jsonify({"ok": True, "discontinue_at": end_date})
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    @ctx.app.post("/admin/api/numbers/default")
    @ctx.login_required
    def admin_default_number():
        data = request.get_json(silent=True) or {}
        extension = str(data.get("extension") or "").strip()
        owner = None if session.get("admin_role") == "admin" else int(session["admin_user_id"])
        # `101` may name a line's own extension: resolve it to the key first, so
        # the caller ID is set on the device the console was looking at.
        if extension.isdigit():
            if len([row for row in ctx.store.list_extensions(owner) if row["digits"] == extension]) > 1:
                return jsonify({
                    "error": f"{extension} is on more than one of your numbers - name the phone number as well"
                }), 400
            extension = ctx.store.extension_key_for_digits(extension, owner)
        if owner is not None and not any(row["key"] == extension for row in ctx.store.list_extensions(owner)):
            return jsonify({"error": "extension not found"}), 404
        try:
            ctx.store.set_default_outbound_number(extension, str(data.get("number") or "").strip())
            return jsonify({"ok": True})
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
