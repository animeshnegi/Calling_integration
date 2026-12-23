from .dialing import normalize_dial_number
import re
import secrets
from functools import wraps
from pathlib import Path
from typing import Any, Callable

from flask import Response, g, jsonify, redirect, request, send_file, send_from_directory, stream_with_context

from .admin_helpers import extension_digits, extension_mailbox, extension_scope
from .config import Config
from . import signalwire_sms
from .voicemail import mailbox_name

E164_RE = re.compile(r"^\+[1-9]\d{7,14}$")
CALL_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
WINDOW_SECONDS = 60
MAX_REQUESTS_PER_WINDOW = 120
MAX_OUTBOUND_CALLS_PER_WINDOW = 30
MAX_OUTBOUND_SMS_PER_WINDOW = 60


def _client_key(scope: str = "api") -> str:
    # Do not trust a caller-supplied X-Forwarded-For header for security controls.
    return f"{scope}:{request.remote_addr or 'unknown'}"


def _rate_limited(scope: str = "api", limit: int = MAX_REQUESTS_PER_WINDOW) -> bool:
    from flask import current_app
    identity = getattr(g, "api_client", None)
    if scope == "outbound" and getattr(g, "api_owner_id", None) is not None:
        identity = f"tenant:{g.api_owner_id}"
    key = f"{scope}:{identity}" if identity else _client_key(scope)
    return current_app.extensions["rate_limiter"].limited(key, limit, WINDOW_SECONDS)


def require_token(scope_or_fn=None):
    """Authenticate a scoped database API key or the legacy environment master token."""
    required_scope = scope_or_fn if isinstance(scope_or_fn, str) else None

    def decorator(fn: Callable):
        @wraps(fn)
        def wrapped(*args: Any, **kwargs: Any):
            from flask import current_app
            service = current_app.extensions.get("telephony_service")
            config = getattr(service, "config", Config)
            supplied = request.headers.get("Authorization", "")
            token = supplied[7:] if supplied.startswith("Bearer ") else ""
            if not token:
                if _rate_limited("unauthenticated"):
                    return jsonify({"error": "rate limit exceeded"}), 429
                return jsonify({"error": "unauthorized"}), 401
            if config.TELEPHONY_TOKEN and secrets.compare_digest(token, config.TELEPHONY_TOKEN):
                g.api_client = "legacy-master"
                g.api_owner_id = None
                if _rate_limited("identity"):
                    return jsonify({"error": "rate limit exceeded"}), 429
                return fn(*args, **kwargs)
            identity = service.settings_store.authenticate_api_key(token, required_scope) if service.settings_store else None
            if identity is False:
                if _rate_limited("unauthenticated"):
                    return jsonify({"error": "rate limit exceeded"}), 429
                return jsonify({"error": "insufficient API key scope"}), 403
            if not identity:
                if _rate_limited("unauthenticated"):
                    return jsonify({"error": "rate limit exceeded"}), 429
                return jsonify({"error": "unauthorized"}), 401
            g.api_client = f"key:{identity['id']}"
            g.api_owner_id = identity.get("owner_user_id")
            if _rate_limited("identity"):
                return jsonify({"error": "rate limit exceeded"}), 429
            return fn(*args, **kwargs)
        return wrapped

    return decorator(scope_or_fn) if callable(scope_or_fn) else decorator


def _configured_default_extension(service) -> str:
    if service.settings_store:
        configured = str(service.settings_store.get_settings().get("default_extension", "")).strip()
        if configured.isdigit() and 101 <= int(configured) <= 999:
            if any(row["extension"] == configured and row["active"] for row in service.settings_store.list_extensions()):
                return configured
    return service.config.DEFAULT_EXTENSION


def register_routes(app, service):
    def api_owner_id():
        return getattr(g, "api_owner_id", None)

    def api_extensions():
        return service.settings_store.list_extensions(api_owner_id()) if service.settings_store and api_owner_id() is not None else (service.settings_store.list_extensions() if service.settings_store else [])

    def call_allowed(call):
        owner = api_owner_id()
        return bool(call) and (owner is None or call.owner_user_id == owner)

    def build_call(data, reserved_call_id=None):
        if not isinstance(data, dict):
            return None, (jsonify({"error": "JSON object required"}), 400)
        if not service.ari_ready():
            return None, (jsonify({"error": "telephony event service is not ready"}), 503)
        phone = str(data.get("phone", "")).strip()
        # The customer's own default outbound extension comes first, then the
        # platform's, then whichever active extension they own.
        if api_owner_id() is not None:
            # The default of the account is a key - one line's 101, never digits
            # that two lines could both mean.
            owned_default = ""
            if service.settings_store:
                owned_default = service.settings_store.call_default_for("outbound", api_owner_id())
            owned_default = owned_default or next((row["key"] for row in api_extensions() if row["active"]), "")
        else:
            owned_default = _configured_default_extension(service)
        extension = str(data.get("extension") or owned_default).strip()
        provider = str(data.get("provider") or "").strip() or None
        if not phone:
            return None, (jsonify({"error": "phone is required"}), 400)
        source = service.settings_store.get_outbound_number(extension) if service.settings_store else None
        phone = normalize_dial_number(phone, source["number"] if source else "")
        if not E164_RE.fullmatch(phone):
            return None, (jsonify({"error": "phone must be a valid E.164 number"}), 400)
        digits = extension_digits(extension)
        if not digits.isdigit() or not 101 <= int(digits) <= 999:
            return None, (jsonify({"error": "Extension must be a 3-digit number from 101 to 999"}), 400)
        # The digits name the number's own extension - `104` is the 104 of the line
        # it is on - so a request that names them while two lines both hold them is
        # refused instead of guessed, and the caller names the number (`104@+1…`).
        configured = [row for row in api_extensions() if row["active"]]
        matches = [
            row for row in configured
            if str(row["key"]) == extension or (not extension_scope(extension) and row["extension"] == digits)
        ]
        if not matches:
            return None, (jsonify({"error": "extension is not configured"}), 400)
        if len(matches) > 1:
            return None, (
                jsonify({"error": f"{digits} is on more than one of your numbers - name the phone number as well"}),
                400,
            )
        extension = str(matches[0]["key"])
        try:
            call = service.start_outbound(
                phone=phone,
                extension=extension,
                **({"call_id": reserved_call_id} if reserved_call_id else {}),
                contact_id=data.get("contact_id"),
                member_id=data.get("member_id"),
                provider=provider,
                caller_id_number=str(data.get("caller_id_number") or "").strip() or None,
            )
        except RuntimeError as exc:
            message = str(exc)
            if message.startswith(("No active callback number", "The selected callback number", "No active SIP provider")):
                return None, (jsonify({"error": message}), 400)
            app.logger.exception("Asterisk failed to start outbound call")
            return None, (jsonify({"error": "telephony service unavailable"}), 502)
        except Exception:
            app.logger.exception("Asterisk failed to start outbound call")
            return None, (jsonify({"error": "telephony service unavailable"}), 502)
        return call, None

    @app.get("/health")
    def health():
        try:
            service.asterisk.health()
            ready = service.ari_ready()
            return jsonify({"ok": ready, "asterisk": "reachable", "ari_ready": ready}), (200 if ready else 503)
        except Exception:
            app.logger.exception("Asterisk health check failed")
            return jsonify({"ok": False, "error": "telephony service unavailable", "ari_ready": service.ari_ready()}), 503

    @app.get("/api/v1/extensions")
    @require_token("config:read")
    def list_extensions():
        if service.settings_store:
            rows = api_extensions()
            active = [row["extension"] for row in rows if row["active"]]
            # The keys name one device each (`101@+13025550001`), which is what a
            # caller sends to reach a line's own 101 while another line holds the
            # same digits. The digits stay for a caller that reads the short list.
            keys = [row["key"] for row in rows if row["active"]]
            if api_owner_id() is not None:
                chosen = service.settings_store.call_default_for("outbound", api_owner_id()) if service.settings_store else ""
                return jsonify({
                    "extensions": active, "keys": keys,
                    "default_extension": chosen or (keys[0] if keys else ""),
                })
            return jsonify({
                "extensions": active, "keys": keys,
                "default_extension": _configured_default_extension(service),
            })
        return jsonify({"extensions": list(service.config.ASTERISK_EXTENSIONS), "default_extension": service.config.DEFAULT_EXTENSION})

    @app.get("/api/v1/numbers")
    @require_token("config:read")
    def list_numbers():
        extension = request.args.get("extension", "").strip()
        rows = service.settings_store.list_numbers(api_owner_id()) if service.settings_store and api_owner_id() is not None else (service.settings_store.list_numbers() if service.settings_store else [])
        if extension:
            # The link is stored as a key, so the digits are read against each
            # number's own extension set: `?extension=101` narrows to the numbers
            # whose own 101 answers them - two such numbers are both listed - while
            # a key or a mailbox name names one line.
            wanted = mailbox_name(extension)
            digits = extension_digits(extension).partition("-")[0]
            scope = extension_scope(extension) or (wanted.partition("-")[2] if "-" in wanted else "")
            scope = re.sub(r"[^0-9]", "", scope)
            carrying = {
                str(row["number"]) for row in api_extensions()
                if row["active"] and str(row["extension"]) == digits
            }

            def answers(row):
                link = str(row["inbound_extension"] or "")
                if link and link in {extension, wanted}:
                    return True
                if scope:
                    return re.sub(r"[^0-9]", "", str(row["number"])) == scope
                return str(row["number"]) in carrying

            rows = [row for row in rows if answers(row)]
        if api_owner_id() is not None:
            for row in rows:
                row.pop("provider", None)
        return jsonify({"numbers": rows})

    @app.get("/api/v1/providers")
    @require_token("config:read")
    def list_providers():
        rows = [] if api_owner_id() is not None else (service.settings_store.list_providers() if service.settings_store else [])
        return jsonify({"providers": rows})

    @app.get("/api/v1/calls")
    @require_token("calls:read")
    def list_calls():
        try:
            limit = min(100, max(1, int(request.args.get("limit", "50"))))
            offset = max(0, int(request.args.get("offset", "0")))
        except ValueError:
            return jsonify({"error": "invalid pagination"}), 400
        extension = request.args.get("extension", "").strip() or None
        status = request.args.get("status", "").strip() or None
        query = request.args.get("q", "").strip()[:100] or None
        owned = [row["key"] for row in api_extensions()] if api_owner_id() is not None else None
        if extension and owned is not None and extension.isdigit():
            extension, problem = service.settings_store.resolve_requested_extension(extension, api_owner_id())
            if problem:
                return jsonify({"error": problem}), (404 if problem == "Extension not found" else 400)
        if extension and owned is not None and extension not in owned:
            return jsonify({"error": "extension not found"}), 404
        calls, total = service.store.search(extension=extension, owner_user_id=api_owner_id(), status=status, query=query, limit=limit, offset=offset)
        return jsonify({"calls": [call.to_dict() for call in calls], "total": total, "limit": limit, "offset": offset})

    @app.post("/api/v1/calls")
    @require_token("calls:write")
    def create_call():
        if _rate_limited("outbound", MAX_OUTBOUND_CALLS_PER_WINDOW):
            return jsonify({"error": "outbound call rate limit exceeded"}), 429
        request_key = request.headers.get("Idempotency-Key", "").strip()
        client = getattr(g, "api_client", "unknown")
        if request_key and (len(request_key) < 8 or len(request_key) > 128 or not re.fullmatch(r"[A-Za-z0-9._:-]+", request_key)):
            return jsonify({"error": "invalid Idempotency-Key"}), 400
        data = request.get_json(silent=True)
        reserved_id = None
        if request_key:
            from .idempotency import reserve
            try:
                claimed, reserved_id = reserve(service.settings_store.database, client, request_key, data)
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 409
            prior = service.store.get(reserved_id)
            if prior:
                return jsonify({"call": prior.to_dict(), "idempotent_replay": True}), 200
            if not claimed:
                return jsonify({"error": "an identical call request is already in progress"}), 409
        call, error = build_call(data, reserved_id)
        if error:
            # Never release a reservation after an ambiguous originate failure.
            # Once the lease expires, the same primary key fences a late writer.
            return error
        return jsonify({"call": call.to_dict(), "idempotent_replay": False}), 201

    @app.post("/api/v1/browser/call")
    @require_token("calls:write")
    def browser_call():
        if not service.config.ENABLE_BROWSER_API:
            return jsonify({"error": "browser call API is disabled"}), 404
        if _rate_limited("outbound", MAX_OUTBOUND_CALLS_PER_WINDOW):
            return jsonify({"error": "outbound call rate limit exceeded"}), 429
        call, error = build_call(request.get_json(silent=True))
        if error:
            return error
        return jsonify({"call": call.to_dict()}), 201

    @app.get("/api/v1/calls/<call_id>")
    @require_token("calls:read")
    def get_call(call_id: str):
        if not CALL_ID_RE.fullmatch(call_id):
            return jsonify({"error": "call not found"}), 404
        call = service.store.get(call_id)
        if not call_allowed(call):
            return jsonify({"error": "call not found"}), 404
        return jsonify({"call": call.to_dict()})

    @app.post("/api/v1/calls/<call_id>/hangup")
    @require_token("calls:write")
    def hangup_call(call_id: str):
        if not CALL_ID_RE.fullmatch(call_id):
            return jsonify({"error": "call not found"}), 404
        existing = service.store.get(call_id)
        if not call_allowed(existing):
            return jsonify({"error": "call not found"}), 404
        call = service.hangup(call_id)
        return jsonify({"call": call.to_dict()})

    @app.get("/api/v1/recordings")
    @require_token("recordings:read")
    def list_recordings():
        calls = [call.to_dict() for call in service.store.all() if call.recording_name and call_allowed(call)]
        return jsonify({"recordings": calls})

    @app.get("/api/v1/recordings/<call_id>/file")
    @require_token("recordings:read")
    def recording_file(call_id: str):
        if not CALL_ID_RE.fullmatch(call_id):
            return jsonify({"error": "recording not found"}), 404
        call = service.store.get(call_id)
        if not call_allowed(call) or not call.recording_name or call.recording_status not in {"finalized", "available"}:
            return jsonify({"error": "recording not found"}), 404
        upstream = service.asterisk.open_stored_recording(call.recording_name, request.headers.get("Range"))
        if upstream is None:
            return jsonify({"error": "recording not found"}), 404

        def body():
            try:
                yield from upstream.iter_content(64 * 1024)
            finally:
                upstream.close()

        headers = {"Content-Disposition": f'inline; filename="{call.recording_name}.{call.recording_format or "wav"}"'}
        for header in ("Content-Length", "Content-Range", "Accept-Ranges"):
            if upstream.headers.get(header):
                headers[header] = upstream.headers[header]
        return Response(
            stream_with_context(body()), status=upstream.status_code,
            content_type=upstream.headers.get("Content-Type", "application/octet-stream"), headers=headers,
            direct_passthrough=True,
        )

    def api_mailboxes() -> dict[str, dict]:
        """The mailboxes the token's own extensions own, by mailbox name.

        Voicemail is number-scoped, so every extension's mailbox is
        `101-13025550001` and two lines' 101s are two boxes, each with its own
        messages - never one shared `101`.
        """
        return {
            extension_mailbox(str(row.get("key") or row["extension"])): row
            for row in api_extensions()
            if row.get("voicemail_enabled")
        }

    def api_resolve_mailbox(value: str):
        """One mailbox name, from a mailbox name, a key or unambiguous digits.

        A three-digit extension is resolved only within the current phone number,
        so bare digits that name several of the token's own extensions are refused
        instead of guessed: the caller names the mailbox (`101-13025550001`).
        Returns the mailbox name and, on failure, the response to send back.
        """
        text = str(value or "").strip()
        if not text:
            return "", None
        names = api_mailboxes()
        wanted = mailbox_name(text)
        if wanted in names:
            return wanted, None
        matches = [name for name, row in names.items() if str(row["extension"]) == text] if text.isdigit() else []
        if len(matches) > 1:
            return "", (
                jsonify({"error": f"{text} is on more than one of your numbers - name the mailbox as "
                                  "<digits>-<number>"}),
                400,
            )
        if matches:
            return matches[0], None
        return "", (jsonify({"error": "voicemail mailbox not found"}), 404)

    def api_mailbox_allowed(mailbox: str) -> bool:
        if api_owner_id() is None:
            return True
        return mailbox_name(mailbox) in api_mailboxes()

    def sms_ready():
        """(sms_service, config) or None - SMS routes fail closed when disabled."""
        sms = getattr(service, "sms_service", None)
        if sms is None or not getattr(service, "settings_store", None):
            return None, None
        try:
            config = service.settings_store.get_sms_config()
        except Exception:
            return None, None
        return (sms, config) if config.get("enabled") else (None, None)

    @app.get("/api/v1/sms/messages")
    @require_token("sms:read")
    def list_sms():
        sms, _ = sms_ready()
        if sms is None:
            return jsonify({"error": "sms is not enabled"}), 503
        try:
            limit = min(100, max(1, int(request.args.get("limit", "50"))))
        except ValueError:
            return jsonify({"error": "invalid limit"}), 400
        rows = service.settings_store.list_sms_messages(api_owner_id(), limit=limit)
        return jsonify({"messages": rows, "limit": limit})

    @app.post("/api/v1/sms/send")
    @require_token("sms:write")
    def send_sms_route():
        if _rate_limited("sms", MAX_OUTBOUND_SMS_PER_WINDOW):
            return jsonify({"error": "sms rate limit exceeded"}), 429
        sms, _ = sms_ready()
        if sms is None:
            return jsonify({"error": "sms is not enabled"}), 503
        data = request.get_json(silent=True) or {}
        try:
            payload = sms.send(
                to=data.get("to"), from_number=data.get("from"),
                body=data.get("body"), owner_user_id=api_owner_id(),
            )
        except (ValueError, RuntimeError, signalwire_sms.SignalWireSMSError) as exc:
            return jsonify({"error": str(exc)}), 400 if isinstance(exc, ValueError) else 502
        return jsonify({
            "message": {"sid": payload.get("sid"), "status": payload.get("status"),
                        "to": payload.get("to"), "from": payload.get("from"),
                        "direction": payload.get("direction")},
        }), 201

    @app.get("/api/v1/voicemail/mailboxes")
    @require_token("voicemail:read")
    def list_voicemail_mailboxes():
        messages = app.extensions["voicemail_store"].list_messages()
        if api_owner_id() is not None:
            messages = [message for message in messages if api_mailbox_allowed(message["mailbox"])]
        counts: dict[str, dict[str, int]] = {}
        for message in messages:
            mailbox_counts = counts.setdefault(message["mailbox"], {"new": 0, "old": 0, "urgent": 0, "total": 0})
            mailbox_counts["total"] += 1
            mailbox_counts["new" if message["folder"] == "inbox" else message["folder"]] += 1
        mailboxes = []
        for extension in api_extensions():
            if not extension.get("voicemail_enabled"):
                continue
            mailbox = extension_mailbox(str(extension.get("key") or extension["extension"]))
            mailboxes.append({
                "extension": extension["extension"], "key": extension.get("key", extension["extension"]),
                "number": extension.get("number", ""), "mailbox": mailbox,
                "display_name": extension["display_name"], "active": bool(extension["active"]),
                "counts": counts.get(mailbox, {"new": 0, "old": 0, "urgent": 0, "total": 0}),
            })
        return jsonify({"mailboxes": mailboxes})

    @app.get("/api/v1/voicemails")
    @require_token("voicemail:read")
    def list_voicemails():
        requested = request.args.get("extension", "").strip()
        folder = request.args.get("folder", "").strip() or None
        mailbox, failure = api_resolve_mailbox(requested) if requested else ("", None)
        if failure:
            return failure
        try:
            messages = app.extensions["voicemail_store"].list_messages(mailbox, folder)
            if api_owner_id() is not None:
                messages = [message for message in messages if api_mailbox_allowed(message["mailbox"])]
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify({"voicemails": messages, "total": len(messages)})

    @app.get("/api/v1/voicemails/<mailbox>/<folder>/<message>/file")
    @require_token("voicemail:read")
    def voicemail_file(mailbox: str, folder: str, message: str):
        if not api_mailbox_allowed(mailbox):
            return jsonify({"error": "voicemail not found"}), 404
        path = app.extensions["voicemail_store"].audio_path(mailbox, folder, message)
        if not path:
            return jsonify({"error": "voicemail not found"}), 404
        return send_file(path, conditional=True, as_attachment=False, download_name=f"voicemail-{mailbox}-{message}{path.suffix}")

    @app.post("/api/v1/voicemails/<mailbox>/<folder>/<message>/read")
    @require_token("voicemail:write")
    def voicemail_read(mailbox: str, folder: str, message: str):
        if not api_mailbox_allowed(mailbox):
            return jsonify({"error": "new voicemail not found"}), 404
        if not app.extensions["voicemail_store"].mark_read(mailbox, folder, message):
            return jsonify({"error": "new voicemail not found"}), 404
        return jsonify({"ok": True})

    @app.delete("/api/v1/voicemails/<mailbox>/<folder>/<message>")
    @require_token("voicemail:write")
    def voicemail_delete(mailbox: str, folder: str, message: str):
        if not api_mailbox_allowed(mailbox):
            return jsonify({"error": "voicemail not found"}), 404
        if not app.extensions["voicemail_store"].delete(mailbox, folder, message):
            return jsonify({"error": "voicemail not found"}), 404
        return jsonify({"ok": True})

    @app.get("/api/v1/webhooks")
    @require_token("webhooks:manage")
    def list_webhooks():
        return jsonify({"webhooks": service.settings_store.list_webhooks(owner_user_id=api_owner_id())})

    @app.post("/api/v1/webhooks")
    @require_token("webhooks:manage")
    def save_webhook():
        try:
            webhook_id = service.settings_store.save_webhook(request.get_json(silent=True) or {}, api_owner_id())
            return jsonify({"ok": True, "webhook_id": webhook_id}), 201
        except (ValueError, TypeError) as exc:
            return jsonify({"error": str(exc)}), 400

    @app.delete("/api/v1/webhooks/<int:webhook_id>")
    @require_token("webhooks:manage")
    def delete_webhook(webhook_id: int):
        try:
            service.settings_store.delete_webhook(webhook_id, api_owner_id())
            return jsonify({"ok": True})
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 404

    @app.post("/api/v1/webhooks/<int:webhook_id>/test")
    @require_token("webhooks:manage")
    def test_webhook(webhook_id: int):
        if not any(row["id"] == webhook_id for row in service.settings_store.list_webhooks(owner_user_id=api_owner_id())):
            return jsonify({"error": "webhook not found"}), 404
        result = service.test_webhook(webhook_id)
        status = 200 if result.get("ok") else (404 if result.get("error") == "webhook not found" else 502)
        return jsonify(result), status

    @app.post("/api/v1/calls/<call_id>/disposition")
    @require_token("calls:write")
    def disposition(call_id: str):
        if not CALL_ID_RE.fullmatch(call_id):
            return jsonify({"error": "call not found"}), 404
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({"error": "JSON object required"}), 400
        disposition = str(data.get("disposition", "")).strip()
        notes = str(data.get("notes", "")).strip()
        if len(disposition) > 100 or len(notes) > 2000:
            return jsonify({"error": "disposition or notes too long"}), 400
        if not call_allowed(service.store.get(call_id)):
            return jsonify({"error": "call not found"}), 404
        call = service.store.update(call_id, disposition=disposition or None, notes=notes or None)
        if not call:
            return jsonify({"error": "call not found"}), 404
        service.notify_crm("call.disposition", call)
        return jsonify({"call": call.to_dict()})

    @app.post("/api/v1/webhooks/ari")
    @require_token("*")
    def ari_webhook():
        if not service.config.ENABLE_ARI_WEBHOOK:
            return jsonify({"error": "not found"}), 404
        event = request.get_json(silent=True) or {}
        if not isinstance(event, dict):
            return jsonify({"error": "JSON object required"}), 400
        service.handle_ari_event(event)
        return jsonify({"ok": True})

    @app.post("/api/v1/webhooks/signalwire/sms")
    def signalwire_sms_webhook():
        """Inbound SMS from a number's cXML Application webhook.

        Fail closed: verify the HMAC signature before recording anything.
        Reply with an empty cXML <Response/> so SignalWire never re-sends.
        """
        store = getattr(service, "settings_store", None)
        if store is None:
            return Response("<Response/>", mimetype="text/xml")
        config = store.get_sms_config(include_secrets=True)
        signature = request.headers.get("X-SignalWire-Signature", "")
        params = {key: value for key, value in request.form.items()}
        if not signalwire_sms.validate_signature(config.get("signing_key", ""), signature,
                                                 request.url, params):
            return jsonify({"error": "invalid signature"}), 403
        sms = getattr(service, "sms_service", None)
        if sms is None:
            return Response("<Response/>", mimetype="text/xml")
        sms.record_inbound(
            from_number=params.get("From", ""), to_number=params.get("To", ""),
            body=params.get("Body", ""), provider_message_id=params.get("MessageSid"),
        )
        return Response("<Response/>", mimetype="text/xml")

    @app.post("/api/v1/webhooks/signalwire/sms-status")
    def signalwire_sms_status():
        """Delivery status callback for an outbound message. Idempotent."""
        store = getattr(service, "settings_store", None)
        if store is None:
            return jsonify({"error": "not available"}), 503
        config = store.get_sms_config(include_secrets=True)
        signature = request.headers.get("X-SignalWire-Signature", "")
        params = {key: value for key, value in request.form.items()}
        if not signalwire_sms.validate_signature(config.get("signing_key", ""), signature,
                                                 request.url, params):
            return jsonify({"error": "invalid signature"}), 403
        sms = getattr(service, "sms_service", None)
        if sms is not None:
            sms.apply_status(params.get("MessageSid"), params.get("MessageStatus")
                             or params.get("SmsStatus"), params.get("ErrorCode"))
        return jsonify({"ok": True})

    @app.get("/")
    def index():
        if not service.config.ENABLE_DIAGNOSTIC_UI:
            return jsonify({"error": "not found"}), 404
        return send_from_directory(str(Path(app.root_path).parent / "web"), "index.html")


    @app.get("/favicon.ico")
    def favicon():
        """The tab icon every page links, for the bare probes too.

        Browsers, crawlers and shortcut tools ask for /favicon.ico even when a
        page declares an icon, so this answers with the same image the pages
        link instead of a 404. It is a redirect, not a copy: the brand lives on
        the EngineerIP web property and stays the single source of truth.
        """
        response = redirect(service.config.FAVICON_URL, code=302)
        response.headers["Cache-Control"] = "public, max-age=86400"
        return response

    @app.get("/phone")
    def phone():
        return send_from_directory(str(Path(app.root_path).parent / "web"), "phone.html")

    @app.get("/phone.css")
    def phone_css():
        response = send_from_directory(str(Path(app.root_path).parent / "web"), "phone.css")
        response.headers["Cache-Control"] = "public, max-age=3600"
        return response

    @app.get("/phone.js")
    def phone_js():
        response = send_from_directory(str(Path(app.root_path).parent / "web"), "phone.js")
        response.headers["Cache-Control"] = "public, max-age=3600"
        return response

    @app.get("/phone-hold.wav")
    def phone_hold_music():
        """The same original loop the PBX plays to held plain-SIP phones."""
        response = send_from_directory(
            str(Path(app.root_path).parent / "asterisk" / "moh"),
            "engineerip-hold.wav", mimetype="audio/wav",
        )
        response.headers["Cache-Control"] = "public, max-age=3600"
        return response

    @app.get("/jssip.min.js")
    def phone_sip_stack():
        """The vendored JsSIP browser build the softphone registers with.

        It is served from this origin - not from a CDN - so opening the
        softphone never depends on a third-party host being reachable. The
        JavaScript MIME type is explicit: every response carries nosniff, and a
        script the browser cannot classify is a script the browser refuses to
        run - "SIP library is not loaded" again.
        """
        response = send_from_directory(
            str(Path(app.root_path).parent / "web"), "jssip.min.js", mimetype="text/javascript"
        )
        response.headers["Cache-Control"] = "public, max-age=3600"
        return response

    @app.get("/manifest.json")
    def phone_manifest():
        response = send_from_directory(str(Path(app.root_path).parent / "web"), "manifest.json")
        response.headers["Cache-Control"] = "public, max-age=3600"
        return response

    @app.get("/sw.js")
    def phone_service_worker():
        response = send_from_directory(str(Path(app.root_path).parent / "web"), "sw.js")
        response.headers["Cache-Control"] = "no-cache"
        response.headers["Service-Worker-Allowed"] = "/"
        return response
