""" Extension endpoints. """
from __future__ import annotations

from flask import current_app, jsonify, request, session

from .admin_helpers import extension_digits, extension_key, extension_scope, same_account

def register_extensions_routes(ctx):
    @ctx.app.post("/admin/api/extensions")
    @ctx.login_required
    def admin_extension():
        try:
            data = request.get_json(silent=True) or {}
            owner = data.get("owner_user_id") if session.get("admin_role") == "admin" else int(session["admin_user_id"])
            owner_id = int(owner) if str(owner or "").isdigit() else None
            requested = str(data.get("extension", "")).strip()
            # `101` is not an identity any more: it names the line's own 101 when
            # one row carries those digits, so an edit lands on that row instead of
            # inventing a second extension beside it. With a number named, the
            # request already says which line it means.
            scope = str(data.get("number") or "").strip() or extension_scope(requested)
            if requested.isdigit() and not scope:
                # Two of the account's lines may both hold 101: guessing one would
                # put the device on the wrong desk, so the request has to say which
                # number it means.
                if owner_id is not None:
                    holding = [row for row in ctx.store.list_extensions(owner_id) if row["digits"] == requested]
                    if len(holding) > 1 and not any(not row["number"] for row in holding):
                        raise ValueError(
                            f"Extension {requested} is on more than one number: choose the number this extension belongs to"
                        )
                existing_key = ctx.store.extension_key_for_digits(requested, owner_id)
                if existing_key:
                    data = {**data, "extension": existing_key}
                    requested = existing_key
            scope = str(data.get("number") or "").strip() or extension_scope(requested)
            canonical = extension_key(extension_digits(requested), scope) if extension_digits(requested) else requested
            previous_owner = ctx.store.get_extension_owner(canonical) if canonical else None
            existed = any(row["key"] == canonical for row in ctx.store.list_extensions())
            result = ctx.store.save_extension(data, owner_id, session.get("admin_role") != "admin")
            # A moved extension changes who answers a number every phone already
            # dials, so it is recorded for the operator and the account that lost
            # it is told - their phones can no longer reach it.
            new_owner = ctx.store.get_extension_owner(result)
            if previous_owner is not None and not same_account(previous_owner, new_owner):
                ctx.store.add_activity(
                    new_owner or int(session["admin_user_id"]), int(session["admin_user_id"]),
                    "extension.reassigned", "extension", result,
                    f"Extension {result} moved from {ctx.store._account_label(previous_owner)} "
                    f"to {ctx.store._account_label(new_owner)}",
                )
                ctx.store.add_notification(
                    int(previous_owner), "extension", "Extension reassigned",
                    f"Extension {result} was moved to another account and is no longer in your dial plan.",
                )
            credentials = None
            if owner_id:
                ctx.store.add_activity(owner_id, int(session["admin_user_id"]), "extension.saved", "extension", result, f"Extension {result} configured")
                # The caller created it, so they get the credentials back once:
                # the console shows them with the provisioning summary.
                if not existed:
                    ctx.store.add_activity(
                        owner_id, int(session["admin_user_id"]), "extension.provisioned", "extension", result,
                        f"Extension {result} created with SIP credentials and a default call flow",
                    )
                    credentials = ctx.store.reveal_extension_credentials(result, owner_id)
                    # Past the fifth device a customer needs a menu more than a
                    # list of extensions; the rule lives in the ctx.store.
                    ctx.store.sync_auto_ivr(owner_id)
            ctx.apply_change()
            return jsonify({"ok": True, "extension": result, "created": not existed, "credentials": credentials})
        except (ValueError, TypeError) as exc: return jsonify({"error": str(exc)}), 400

    @ctx.app.post("/admin/api/extensions/<extension>/password")
    @ctx.login_required
    def admin_extension_password(extension):
        """Change the SIP password a device registers with, or generate a new one."""
        try:
            data = request.get_json(silent=True) or {}
            owner = None if session.get("admin_role") == "admin" else int(session["admin_user_id"])
            key, problem = ctx.store.resolve_requested_extension(extension, owner)
            if problem:
                return jsonify({"error": problem}), 400
            extension = key
            result = ctx.store.set_extension_password(extension, str(data.get("password") or ""), owner)
            if result["owner_user_id"] is not None:
                ctx.store.add_activity(
                    result["owner_user_id"], int(session["admin_user_id"]), "extension.password_rotated",
                    "extension", extension, f"SIP password changed for extension {extension}",
                )
            ctx.apply_change()
            return jsonify({"ok": True, "sip_password": result["password"], "source": result["source"]})
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    @ctx.app.get("/admin/api/extensions/<extension>/credentials")
    @ctx.login_required
    def admin_extension_credentials(extension):
        try:
            owner = None if session.get("admin_role") == "admin" else int(session["admin_user_id"])
            key, problem = ctx.store.resolve_requested_extension(extension, owner)
            if problem:
                return jsonify({"error": problem}), 404
            return jsonify({"credentials": ctx.store.reveal_extension_credentials(
                key, owner, request.host.split(":")[0] if request.host else "",
            )})
        except ValueError as exc: return jsonify({"error": str(exc)}), 404

    @ctx.app.get("/admin/api/extensions/next")
    @ctx.login_required
    def admin_next_extension():
        """The extension number a new line would get, for the console to prefill.

        Naming the line answers for that line: every number starts its own set at
        101, so the number the device will live on decides what comes next.
        """
        number = str(request.args.get("number") or "").strip()
        owner = None if session.get("admin_role") == "admin" else int(session["admin_user_id"])
        if number and owner is None:
            owner = ctx.store.get_number_owner(number)
        elif number and owner is not None and ctx.store.get_number_owner(number) not in (None, owner):
            # Another customer's line: its free numbers are not this caller's to see.
            return jsonify({"error": "Phone number not found"}), 404
        return jsonify({
            "extension": ctx.store.next_extension_number(owner, number),
            "number": number,
        })

    @ctx.app.delete("/admin/api/extensions/<extension>")
    @ctx.login_required
    def admin_delete_extension(extension):
        try:
            owner = None if session.get("admin_role") == "admin" else int(session["admin_user_id"])
            key, problem = ctx.store.resolve_requested_extension(extension, owner)
            if problem:
                return jsonify({"error": problem}), 400
            extension = key
            row = ctx.store._extension_row(extension)
            mailboxes = [extension]
            if row:
                mailboxes = [str(row["key"]), str(row["mailbox"]), str(row["digits"])]
            if any(current_app.extensions["voicemail_store"].list_messages(box) for box in dict.fromkeys(mailboxes)):
                raise ValueError("Cannot delete an extension that still has voicemail messages")
            ctx.store.delete_extension(extension, owner); ctx.apply_change(); return jsonify({"ok": True})
        except ValueError as exc: return jsonify({"error": str(exc)}), 400
