""" Console state, call defaults and system board. """
from __future__ import annotations

import os

from datetime import date, datetime, timezone
from flask import current_app, jsonify, request, session

from .admin_helpers import device_registration, extension_mailbox, extension_registration

def register_dashboard_routes(ctx):
    @ctx.app.get("/admin/api/state")
    @ctx.login_required
    def admin_state():
        is_admin = session.get("admin_role") == "admin"
        assigned = str(session.get("admin_extension") or "")
        user_id = int(session["admin_user_id"])
        extensions = ctx.store.list_extensions() if is_admin else ctx.store.list_extensions(user_id)
        owned_extensions = [row["key"] for row in extensions]
        if is_admin:
            voicemail_messages = current_app.extensions["voicemail_store"].list_messages()
            visible_numbers = ctx.store.list_numbers()
        else:
            voicemail_messages = [
                message for ext in owned_extensions
                for message in current_app.extensions["voicemail_store"].list_messages(extension_mailbox(ext))
            ]
            visible_numbers = ctx.store.list_numbers(user_id)
            for number in visible_numbers:
                number.pop("provider", None)
        all_users = ctx.store.list_users() if is_admin else []
        all_sip = ctx.store.list_sip_accounts(None if is_admin else user_id)
        # Whether a phone is signed in right now. A phone that is not registered
        # is the first thing to check when a call does not go through, so every
        # extension and device carries it.
        endpoint_states = current_app.extensions["telephony_service"].endpoint_states()
        if endpoint_states:
            for row in all_sip:
                row["registration_status"] = device_registration(row, endpoint_states)
            for row in extensions:
                row["registration_status"] = extension_registration(row, endpoint_states, all_sip)
        customer_metrics = []
        if is_admin:
            all_numbers = ctx.store.list_numbers()
            all_extensions = ctx.store.list_extensions()
            for customer in (row for row in all_users if row["role"] == "user"):
                customer_metrics.append({
                    **customer,
                    "number_count": sum(row.get("owner_user_id") == customer["id"] for row in all_numbers),
                    "sip_count": sum(row.get("owner_user_id") == customer["id"] for row in all_sip),
                    "extension_count": sum(row.get("owner_user_id") == customer["id"] for row in all_extensions),
                    "payment_status": "overdue" if any(row["user_id"] == customer["id"] and row["status"] == "open" and row["due_at"] < date.today().isoformat() for row in ctx.store.list_invoices()) else "current",
                })
        return jsonify({
            "username": session.get("admin_username"), "email": session.get("admin_email", ""),
            "assigned_extension": assigned, "role": session.get("admin_role"), "is_admin": is_admin,
            # The console scopes owner-bound records (flows, groups) with it.
            "user_id": user_id,
            "csrf_token": session.get("csrf_token"), "extensions": extensions,
            "phone_numbers": visible_numbers,
            "providers": ctx.store.list_providers() if is_admin else [],
            "webhooks": ctx.store.list_webhooks(owner_user_id=None if is_admin else user_id),
            "webhook_deliveries": ctx.store.list_webhook_deliveries(owner_user_id=None if is_admin else user_id),
            "users": all_users,
            "customers": customer_metrics,
            "sip_accounts": all_sip,
            "requests": ctx.store.list_requests(None if is_admin else user_id),
            "pending_request_count": sum(row["status"] == "pending" for row in ctx.store.list_requests(None if is_admin else user_id)),
            "activity": ctx.store.list_activity(None if is_admin else user_id),
            "notifications": ctx.store.list_notifications(user_id),
            "call_routes": ctx.store.list_call_routes(None if is_admin else user_id),
            "routing_flows": ctx.store.list_routing_flows(None if is_admin else user_id),
            "groups": ctx.store.list_groups(None if is_admin else user_id),
            "api_keys": ctx.store.list_api_keys(owner_user_id=None if is_admin else user_id),
            "invoices": ctx.store.list_invoices(None if is_admin else user_id),
            "email_config": ctx.store.get_email_config() if is_admin else {},
            "email_deliveries": ctx.store.list_voicemail_deliveries() if is_admin else [],
            "call_summary": current_app.extensions["telephony_service"].store.summary(
                owner_user_id=user_id if not is_admin else None,
            ),
            "voicemail_summary": {
                "total": len(voicemail_messages), "new": sum(row["folder"] == "inbox" for row in voicemail_messages),
                "old": sum(row["folder"] == "old" for row in voicemail_messages), "urgent": sum(row["folder"] == "urgent" for row in voicemail_messages),
            },
            "settings": ctx.store.get_settings() if is_admin else {},
            # The device provisioning generated with the customer's first
            # number. An administrator owns none, so it is empty for them.
            "primary_extension": ctx.store.primary_extension(user_id) if not is_admin else "",
            # The menu a caller can be given: the voices this deployment can
            # play, the default text, and the point at which the platform adds it
            # to a customer's flows by itself.
            "ivr_voices": ctx.store.ivr_voices(),
            "ivr_default_prompt": ctx.store.IVR_DEFAULT_PROMPT,
            "ivr_auto_above": ctx.store.IVR_AUTO_ABOVE,
            # The platform recording switch, so a customer's own switch can say
            # when it cannot take effect.
            "recording_platform_enabled": ctx.store.recording_platform_enabled(),
            # Where customers register and what the API examples are built from.
            # The administrator sees the stored value; everybody else sees the
            # address their own devices should use.
            "service_address": ctx.store.service_address(request.host.split(":")[0] if request.host else ""),
            "call_defaults": ctx.store.customer_call_defaults(user_id) if not is_admin else {},
        })

    @ctx.app.get("/admin/api/call-defaults")
    @ctx.login_required
    def admin_call_defaults():
        """Where this account's calls go when nothing more specific is chosen."""
        if session.get("admin_role") == "admin":
            requested = str(request.args.get("customer_id") or "")
            if not requested.isdigit():
                return jsonify({"error": "choose a customer"}), 400
            customer_id = int(requested)
            if not ctx.store.get_user(customer_id):
                return jsonify({"error": "customer not found"}), 404
        else:
            customer_id = int(session["admin_user_id"])
        return jsonify({
            "call_defaults": ctx.store.customer_call_defaults(customer_id),
            "extensions": [row["key"] for row in ctx.store.list_extensions(customer_id) if row["active"]],
        })

    @ctx.app.post("/admin/api/call-defaults")
    @ctx.login_required
    def admin_save_call_defaults():
        """The customer decides where their own calls land, not the platform."""
        if session.get("admin_role") == "admin":
            return jsonify({"error": "call defaults belong to the customer"}), 403
        try:
            data = request.get_json(silent=True) or {}
            saved = ctx.store.set_customer_call_defaults(
                int(session["admin_user_id"]),
                str(data.get("outbound") or ""), str(data.get("fallback") or ""),
            )
            ctx.apply_change()
            return jsonify({"ok": True, "call_defaults": saved})
        except (ValueError, TypeError) as exc:
            return jsonify({"error": str(exc)}), 400

    @ctx.app.get("/admin/api/system")
    @ctx.admin_required
    def admin_system():
        """What the platform is doing right now: calls, load and recording work.

        Everything here is measured, never estimated. Asterisk is asked for its
        live channels and endpoints, the call store for what is in progress, and
        the host for its load and memory. Anything unreachable reports zero
        rather than guessing.
        """
        service = current_app.extensions["telephony_service"]
        calls = service.store.all()
        in_progress = [call for call in calls if call.status in {"initiated", "ringing", "answered", "dialing_customer"}]
        today = datetime.now(timezone.utc).date().isoformat()
        by_start = [call for call in calls if str(call.started_at or "").startswith(today)]

        def moment(value):
            try:
                return datetime.fromisoformat(str(value))
            except (TypeError, ValueError):
                return None

        # Peak concurrency today: the most calls overlapping at any instant.
        events = []
        for call in by_start:
            started, ended = moment(call.started_at), moment(call.ended_at)
            if not started:
                continue
            events.append((started, 1))
            events.append((ended or datetime.now(timezone.utc), -1))
        peak, live = 0, 0
        for _, delta in sorted(events, key=lambda item: (item[0], -item[1])):
            live += delta
            peak = max(peak, live)

        try:
            channels = service.asterisk.list_channels() or []
        except Exception:
            channels = []
        try:
            endpoints = [row for row in (service.asterisk.list_endpoints() or [])
                         if str(row.get("technology") or "").lower() == "pjsip"]
        except Exception:
            endpoints = []
        online = sum(1 for row in endpoints if str(row.get("state") or "").lower() in {"online", "available"})

        cpu_count = os.cpu_count() or 1
        try:
            load1, load5, load15 = os.getloadavg()
        except OSError:
            load1 = load5 = load15 = 0.0
        memory_total = memory_available = 0
        try:
            with open("/proc/meminfo", "r", encoding="utf-8") as handle:
                for line in handle:
                    if line.startswith("MemTotal:"):
                        memory_total = int(line.split()[1]) * 1024
                    elif line.startswith("MemAvailable:"):
                        memory_available = int(line.split()[1]) * 1024
        except OSError:
            pass

        running = [call for call in calls if call.recording_status == "recording"]
        return jsonify({
            "calls": {
                "in_progress": len(in_progress),
                "ringing": sum(1 for call in in_progress if call.status == "ringing"),
                "connected": sum(1 for call in in_progress if call.status == "answered"),
                "peak_today": peak,
                "today": len(by_start),
                "answered_today": sum(1 for call in by_start if call.answered),
            },
            "channels": {"active": len(channels)},
            "devices": {"online": online, "total": len(endpoints)},
            "recordings": {
                "in_progress": len(running),
                "today": sum(1 for call in by_start if call.recording_name),
            },
            "host": {
                "load_1": round(load1, 2), "load_5": round(load5, 2), "load_15": round(load15, 2),
                "cpu_count": cpu_count, "load_pct": min(100, round((load1 / cpu_count) * 100)),
                "memory_total": memory_total, "memory_available": memory_available,
                "memory_pct": round(((memory_total - memory_available) / memory_total) * 100) if memory_total else 0,
            },
        })
