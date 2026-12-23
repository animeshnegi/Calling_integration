""" Call history, analytics, placing calls and recordings. """
from __future__ import annotations

import csv
import io
import re

from datetime import date, timedelta
from flask import Response, current_app, jsonify, request, session, stream_with_context

from .admin_helpers import extension_scope
from .dialing import normalize_dial_number

def register_calls_routes(ctx):
    @ctx.app.get("/admin/api/calls")
    @ctx.login_required
    def admin_calls():
        extension = request.args.get("extension", "").strip()
        owned_extensions = None
        if session.get("admin_role") != "admin":
            owner = int(session["admin_user_id"])
            # The history reads the exact extension (`101@+13025550001`), while a
            # caller may name the digits - which name one row of this account, and
            # nothing at all when several carry them.
            owned_extensions = ctx.store.call_extension_names(owner)
            if extension.isdigit():
                key, problem = ctx.store.resolve_requested_extension(extension, owner)
                if problem:
                    return jsonify({"error": problem}), (404 if problem == "Extension not found" else 400)
                extension = key
            if extension and extension not in owned_extensions:
                return jsonify({"error": "extension not found"}), 404
        status = request.args.get("status", "").strip()
        query = request.args.get("q", "").strip()[:100]
        number = request.args.get("number", "").strip()
        recordings_only = request.args.get("recordings", "false").lower() == "true"
        if extension and not (
            (extension.isdigit() and 101 <= int(extension) <= 999) or extension_scope(extension)
        ):
            return jsonify({"error": "invalid extension"}), 400
        if number:
            if not re.fullmatch(r"\+[1-9]\d{7,14}", number):
                return jsonify({"error": "invalid number"}), 400
            visible_numbers = ctx.store.list_numbers(None if session.get("admin_role") == "admin" else int(session["admin_user_id"]))
            if not any(str(row["number"]) == number for row in visible_numbers):
                return jsonify({"error": "number not found"}), 404
        if status and not re.fullmatch(r"[a-z_]{1,40}", status):
            return jsonify({"error": "invalid status"}), 400
        try:
            limit = min(100, max(1, int(request.args.get("limit", "50"))))
            offset = max(0, int(request.args.get("offset", "0")))
        except ValueError:
            return jsonify({"error": "invalid pagination"}), 400
        calls, total = current_app.extensions["telephony_service"].store.search(
            extension=extension or None, owner_user_id=int(session["admin_user_id"]) if session.get("admin_role") != "admin" else None,
            status=status or None, recordings_only=recordings_only,
            query=query or None, number=number or None, limit=limit, offset=offset,
        )
        return jsonify({"calls": [call.to_dict() for call in calls], "total": total, "limit": limit, "offset": offset})

    def visible_call_rows():
        calls = current_app.extensions["telephony_service"].store.all()
        if session.get("admin_role") == "admin":
            return calls
        return [call for call in calls if call.owner_user_id == int(session["admin_user_id"])]

    @ctx.app.get("/admin/api/calls/export.csv")
    @ctx.login_required
    def export_calls_csv():
        recordings_only = request.args.get("recordings", "false").lower() == "true"
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["Call ID", "Started", "Direction", "Caller / destination", "Assigned number", "Extension", "Status", "Answered", "Duration seconds", "Provider", "Recording status"])
        def csv_safe(value):
            text = str(value or "")
            return f"'{text}" if text.startswith(("=", "+", "-", "@")) else text
        for call in visible_call_rows():
            if recordings_only and not call.recording_name:
                continue
            writer.writerow([csv_safe(value) for value in [call.call_id, call.started_at, call.direction, call.phone, call.caller_id_number, call.extension, call.status, "yes" if call.answered else "no", call.duration_seconds or 0, call.provider or "", call.recording_status or ""]])
        filename = "recordings.csv" if recordings_only else "call-history.csv"
        return Response(output.getvalue(), mimetype="text/csv", headers={"Content-Disposition": f'attachment; filename="{filename}"'})

    @ctx.app.get("/admin/api/analytics")
    @ctx.login_required
    def call_analytics():
        calls = visible_call_rows()
        cutoff = (date.today() - timedelta(days=13)).isoformat()
        recent = [call for call in calls if str(call.started_at)[:10] >= cutoff]
        answered = sum(bool(call.answered) for call in calls)
        missed = sum(call.direction == "inbound" and not call.answered for call in calls)
        completed_durations = [int(call.duration_seconds or 0) for call in calls if call.answered]
        days = {(date.today() - timedelta(days=offset)).isoformat(): {"total": 0, "answered": 0} for offset in range(13, -1, -1)}
        extensions = {}
        for call in calls:
            bucket = extensions.setdefault(call.extension, {"extension": call.extension, "total": 0, "answered": 0, "duration_seconds": 0})
            bucket["total"] += 1
            bucket["answered"] += int(bool(call.answered))
            bucket["duration_seconds"] += int(call.duration_seconds or 0)
        for call in recent:
            key = str(call.started_at)[:10]
            if key in days:
                days[key]["total"] += 1
                days[key]["answered"] += int(bool(call.answered))
        return jsonify({
            "total": len(calls), "answered": answered, "missed": missed,
            "answer_rate": round(answered * 100 / len(calls), 1) if calls else 0,
            "average_duration_seconds": round(sum(completed_durations) / len(completed_durations)) if completed_durations else 0,
            "inbound": sum(call.direction == "inbound" for call in calls),
            "outbound": sum(call.direction == "outbound" for call in calls),
            "daily": [{"date": key, **value} for key, value in days.items()],
            "extensions": sorted(extensions.values(), key=lambda row: row["total"], reverse=True)[:10],
        })

    @ctx.app.post("/admin/api/calls")
    @ctx.login_required
    def admin_start_call():
        # Placing a call is the customer's own action with their own line: an
        # administrator manages accounts and never dials on somebody's behalf.
        if session.get("admin_role") == "admin":
            return jsonify({"error": "administrators manage the platform and do not place calls"}), 403
        data = request.get_json(silent=True) or {}
        phone = str(data.get("phone", "")).strip()
        extension = str(data.get("extension") or "").strip()
        owner = None if session.get("admin_role") == "admin" else int(session["admin_user_id"])
        available = ctx.store.list_extensions(owner)
        if extension.isdigit():
            # The app and the API send the three digits their user dialled. They
            # name one extension while only one of the account's carries them;
            # with several the phone number has to be named as well.
            if len([row for row in available if row["digits"] == extension]) > 1:
                return jsonify({
                    "error": f"{extension} is on more than one of your numbers - name the phone number as well"
                }), 400
            extension = ctx.store.extension_key_for_digits(extension, owner)
        if not any(row["key"] == extension and row["active"] for row in available):
            return jsonify({"error": "Active extension is required"}), 400
        source = ctx.store.get_outbound_number(extension)
        phone = normalize_dial_number(phone, source["number"] if source else "")
        if not re.fullmatch(r"\+[1-9]\d{7,14}", phone):
            return jsonify({"error": "Phone must include a valid country code"}), 400
        try:
            call = current_app.extensions["telephony_service"].start_outbound(
                phone=phone, extension=extension, contact_id=data.get("contact_id"), member_id=data.get("member_id"),
                caller_id_number=str(data.get("caller_id_number") or "").strip() or None,
            )
            return jsonify({"call": call.to_dict()}), 201
        except RuntimeError as exc:
            message = str(exc)
            if message.startswith(("No active callback number", "The selected callback number", "ARI event worker")):
                return jsonify({"error": message}), 400
            current_app.logger.exception("Admin call start failed")
            return jsonify({"error": "telephony service unavailable"}), 502
        except Exception:
            current_app.logger.exception("Admin call start failed")
            return jsonify({"error": "telephony service unavailable"}), 502

    @ctx.app.delete("/admin/api/recordings/<call_id>")
    @ctx.login_required
    def admin_delete_recording(call_id):
        service = current_app.extensions["telephony_service"]
        call = service.store.get(call_id)
        if (not call or (session.get("admin_role") != "admin"
                         and call.owner_user_id != int(session["admin_user_id"]))):
            return jsonify({"error": "recording not found"}), 404
        if call.recording_status == "deleted":
            return jsonify({"ok": True})
        if not call.recording_name and call.recording_status != "failed":
            return jsonify({"error": "recording not found"}), 404
        if not call.ended_at or call.recording_status in {"recording", "finalizing"}:
            return jsonify({"error": "Wait for the call and recording to finish before deleting"}), 409
        if call.recording_name:
            try:
                deleted = service.asterisk.delete_stored_recording(call.recording_name, missing_ok=True)
            except Exception:
                current_app.logger.exception("Recording deletion failed for call %s", call_id)
                deleted = False
            if not deleted:
                return jsonify({"error": "Asterisk could not delete the audio. Nothing was removed from the list; try again after checking ARI connectivity."}), 502
        service.store.update(call_id, recording_status="deleted", recording_path=None, recording_error=None)
        return jsonify({"ok": True})

    @ctx.app.get("/admin/api/recordings/<call_id>/file")
    @ctx.login_required
    def admin_recording_file(call_id):
        service = current_app.extensions["telephony_service"]
        call = service.store.get(call_id)
        if call and session.get("admin_role") != "admin" and call.owner_user_id != int(session["admin_user_id"]):
            return jsonify({"error": "recording not found"}), 404
        if not call or not call.recording_name or call.recording_status not in {"finalized", "available"}:
            return jsonify({"error": "recording not found"}), 404
        upstream = service.asterisk.open_stored_recording(call.recording_name, request.headers.get("Range"))
        if upstream is None:
            return jsonify({"error": "recording not found"}), 404
        disposition = "attachment" if request.args.get("download") == "1" else "inline"
        headers = {"Content-Disposition": f'{disposition}; filename="{call.recording_name}.{call.recording_format or "wav"}"'}
        for header in ("Content-Length", "Content-Range", "Accept-Ranges"):
            if upstream.headers.get(header):
                headers[header] = upstream.headers[header]
        def body():
            try:
                yield from upstream.iter_content(64 * 1024)
            finally:
                upstream.close()
        return Response(
            stream_with_context(body()), status=upstream.status_code,
            content_type=upstream.headers.get("Content-Type", "application/octet-stream"), headers=headers,
            direct_passthrough=True,
        )
