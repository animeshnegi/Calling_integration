""" Voicemail greetings and inboxes. """
from __future__ import annotations

from flask import current_app, jsonify, request, session, send_file

from .admin_helpers import extension_digits, extension_mailbox
from .voicemail import mailbox_name

def register_voicemail_routes(ctx):
    def mailbox_allowed(mailbox: str) -> bool:
        """May this session hear that mailbox?

        A mailbox is a key (`101@+13025550001`), its name on disk
        (`101-13025550001`) or the digits a customer reads (`101`), so all three
        are answered - and only for the account that owns the extension.
        """
        if session.get("admin_role") == "admin":
            return True
        wanted = str(mailbox)
        for row in ctx.store.list_extensions(int(session["admin_user_id"])):
            key = str(row["key"])
            if wanted in {key, str(row["mailbox"]), extension_digits(key)}:
                return True
        return False

    def greeting_mailbox(extension):
        # Require an exact scoped key/mailbox, never guess between two 101s.
        owner = None if session.get("admin_role") == "admin" else int(session["admin_user_id"])
        row = next((row for row in ctx.store.list_extensions(owner)
                    if extension in {str(row["key"]), extension_mailbox(row["key"])}), None)
        return extension_mailbox(row["key"]) if row else None

    @ctx.app.route("/admin/api/voicemail-greetings/<extension>", methods=["GET", "POST", "DELETE"])
    @ctx.login_required
    def admin_voicemail_greeting(extension):
        mailbox = greeting_mailbox(extension)
        if not mailbox:
            return jsonify({"error": "extension not found"}), 404
        voicemail = current_app.extensions["voicemail_store"]
        try:
            if request.method == "POST":
                # Flask's normal 64 KiB API cap is too small for PCM audio.
                # Override only this authenticated, ownership-checked upload;
                # retain a bounded multipart allowance and validate audio below.
                request.max_content_length = 2_100_000
                if request.content_length and request.content_length > 2_100_000:
                    return jsonify({"error": "Greeting upload is too large"}), 413
                upload = request.files.get("greeting")
                if not upload:
                    return jsonify({"error": "Choose a greeting audio file"}), 400
                voicemail.save_greeting(mailbox, upload.stream.read(2_000_001))
            elif request.method == "DELETE":
                voicemail.reset_greeting(mailbox)
            path = voicemail.greeting_path(mailbox)
            return jsonify({"custom": bool(path), "mailbox": mailbox})
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    @ctx.app.get("/admin/api/voicemail-greetings/<extension>/file")
    @ctx.login_required
    def admin_voicemail_greeting_file(extension):
        mailbox = greeting_mailbox(extension)
        if not mailbox:
            return jsonify({"error": "extension not found"}), 404
        path = current_app.extensions["voicemail_store"].greeting_path(mailbox)
        if not path:
            return jsonify({"error": "No personal greeting set"}), 404
        response = send_file(path, conditional=True)
        response.headers["Cache-Control"] = "private, no-store"
        return response

    @ctx.app.get("/admin/api/voicemails")
    @ctx.login_required
    def admin_voicemails():
        mailbox = request.args.get("extension", "").strip() or None
        owned = None
        if session.get("admin_role") != "admin":
            owner = int(session["admin_user_id"])
            owned = [row["key"] for row in ctx.store.list_extensions(owner)]
            # The customer picks an extension; its messages live in that
            # extension's own mailbox (`101-13025550001`).
            if mailbox and mailbox.isdigit():
                # Two of the account's lines may both hold 101, and their messages
                # are two mailboxes: guessing one would show the wrong line's
                # voicemail, so the request has to name the mailbox.
                holding = [row for row in ctx.store.list_extensions(owner) if row["digits"] == mailbox]
                if len(holding) > 1:
                    return jsonify({
                        "error": f"{mailbox} is on more than one of your numbers - choose the mailbox "
                                 "on the number it belongs to",
                    }), 400
                if holding:
                    mailbox = extension_mailbox(str(holding[0]["key"]))
            if mailbox and mailbox not in owned and mailbox_name(mailbox) not in {
                extension_mailbox(str(ext)) for ext in owned
            }:
                return jsonify({"error": "mailbox not found"}), 404
        folder = request.args.get("folder", "").strip() or None
        try:
            messages = current_app.extensions["voicemail_store"].list_messages(mailbox, folder) if mailbox or owned is None else [message for ext in owned for message in current_app.extensions["voicemail_store"].list_messages(ext, folder)]
            return jsonify({"voicemails": messages, "total": len(messages)})
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    @ctx.app.get("/admin/api/voicemails/<mailbox>/<folder>/<message>/file")
    @ctx.login_required
    def admin_voicemail_file(mailbox, folder, message):
        if not mailbox_allowed(mailbox):
            return jsonify({"error": "forbidden"}), 403
        path = current_app.extensions["voicemail_store"].audio_path(mailbox, folder, message)
        if not path:
            return jsonify({"error": "voicemail not found"}), 404
        return send_file(path, conditional=True, as_attachment=False, download_name=f"voicemail-{mailbox}-{message}{path.suffix}")

    @ctx.app.post("/admin/api/voicemails/<mailbox>/<folder>/<message>/read")
    @ctx.login_required
    def admin_voicemail_read(mailbox, folder, message):
        if not mailbox_allowed(mailbox):
            return jsonify({"error": "forbidden"}), 403
        if not current_app.extensions["voicemail_store"].mark_read(mailbox, folder, message):
            return jsonify({"error": "new voicemail not found"}), 404
        return jsonify({"ok": True})

    @ctx.app.delete("/admin/api/voicemails/<mailbox>/<folder>/<message>")
    @ctx.login_required
    def admin_voicemail_delete(mailbox, folder, message):
        if not mailbox_allowed(mailbox):
            return jsonify({"error": "forbidden"}), 403
        if not current_app.extensions["voicemail_store"].delete(mailbox, folder, message):
            return jsonify({"error": "voicemail not found"}), 404
        return jsonify({"ok": True})
