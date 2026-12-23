""" Groups and customer call routes. """
from __future__ import annotations

from flask import jsonify, request, session


def register_routing_routes(ctx):
    @ctx.app.post("/admin/api/groups")
    @ctx.login_required
    def customer_group():
        """Create or rename a ring group. Customers manage their own; an
        administrator manages one for a customer from the workspace."""
        try:
            data = request.get_json(silent=True) or {}
            if session.get("admin_role") == "admin":
                # The administrator builds groups for the customer whose flow
                # they are editing; the workspace names that customer.
                chosen = str(data.get("owner_user_id") or "").strip()
                owner = int(chosen) if chosen.isdigit() else None
                if not owner:
                    return jsonify({"error": "Choose the customer this group belongs to"}), 400
            else:
                owner = int(session["admin_user_id"])
            data = {**data, "owner_user_id": owner}
            group_id = ctx.store.save_group(data, owner)
            ctx.store.add_activity(owner, int(session["admin_user_id"]), "group.saved", "extension_group", group_id, f"Group {data.get('name')} saved")
            ctx.apply_change(); return jsonify({"ok": True, "group_id": group_id})
        except (ValueError, TypeError) as exc: return jsonify({"error": str(exc)}), 400

    @ctx.app.delete("/admin/api/groups/<int:group_id>")
    @ctx.login_required
    def customer_group_delete(group_id):
        try:
            owner = None if session.get("admin_role") == "admin" else int(session["admin_user_id"])
            group = ctx.store.get_group(group_id, owner)
            ctx.store.delete_group(group_id, owner)
            if group:
                ctx.store.add_activity(group["owner_user_id"], int(session["admin_user_id"]), "group.deleted", "extension_group", group_id, f"Group {group['name']} deleted")
            ctx.apply_change(); return jsonify({"ok": True})
        except ValueError as exc: return jsonify({"error": str(exc)}), 404

    @ctx.app.post("/admin/api/call-routes")
    @ctx.login_required
    def save_customer_call_route():
        """One endpoint for every kind of call flow: a number, an extension or a
        group. The target decides which store call and who owns it."""
        try:
            data = request.get_json(silent=True) or {}
            target_type = str(data.get("target_type") or "number").strip().lower()
            target = str(data.get("target") or "").strip()
            owner = ctx.flow_owner(data, target_type, target, data.get("phone_number"))
            if target_type == "number":
                # An explicit save locks the selected members, even if the flow
                # still looks exactly like the generated 25-second default.
                route = data.get("route") or {}
                for node in route.get("nodes") or []:
                    if isinstance(node, dict):
                        node.pop("auto_expand", None)
                route_id = ctx.store.save_call_route(owner, data)
                label = data.get("phone_number")
            else:
                route_id = ctx.store.save_routing_flow(owner, data, target_type=target_type, target=target or None)
                label = f"{target_type} {target}"
            # A flow saved by a customer who is past five devices still gets the
            # menu: the rule is about every workflow, not only the ones that
            # existed when the sixth device was created. What was added is
            # reported, so the console can say it instead of changing the stored
            # flow silently.
            added = ctx.store.sync_auto_ivr(owner)
            who = "operator" if session.get("admin_role") == "admin" else "customer"
            kind = "call_route" if target_type == "number" else "routing_flow"
            ctx.store.add_activity(owner, int(session["admin_user_id"]), "route.saved", kind, route_id, f"Call flow for {label} updated by the {who}")
            # The store is only the plan - the PBX runs the rendered mailboxes
            # and dialplan. Every sibling mutation (extensions, SIP accounts)
            # applies here, and flows used to skip it: a saved voicemail box
            # then existed nowhere Asterisk could see it, so VoiceMail() failed
            # at ring-out while every store-reading test stayed green.
            warning = ctx.apply_change()
            return jsonify({"ok": True, "route_id": route_id, "auto_ivr": added, "warning": warning})
        except (ValueError, TypeError) as exc:
            return jsonify({"error": str(exc)}), 400

    @ctx.app.delete("/admin/api/call-routes/<int:route_id>")
    @ctx.login_required
    def delete_customer_call_route(route_id):
        """Removes an extension or group flow so it can be rebuilt from the
        default; number flows keep their own endpoint behaviour."""
        try:
            owner = None if session.get("admin_role") == "admin" else int(session["admin_user_id"])
            ctx.store.delete_routing_flow(route_id, owner)
            ctx.apply_change(); return jsonify({"ok": True})
        except ValueError as exc: return jsonify({"error": str(exc)}), 404
