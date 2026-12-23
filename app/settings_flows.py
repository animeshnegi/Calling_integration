""" Routing flows (number/extension/group targets). """
from __future__ import annotations

import json
import re

from typing import Any


class SettingsFlowsMixin:
    def list_routing_flows(self, owner_user_id: int | None = None, target_type: str | None = None):
        """Call flows written for one extension or one group.

        Number flows live in `call_routes`: that table carries a legacy UNIQUE
        constraint on the number column, so a second kind of target gets its own
        table with the key it actually needs.
        """
        import json
        clauses, params = [], []
        if owner_user_id is not None:
            clauses.append("owner_user_id=?"); params.append(int(owner_user_id))
        if target_type:
            clauses.append("target_type=?"); params.append(str(target_type))
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as db:
            rows = db.execute(
                f"SELECT id,owner_user_id,target_type,target,name,route_json,active,created_at,updated_at FROM routing_flows{where} ORDER BY target_type,target",
                tuple(params),
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row); item["route"] = json.loads(item.pop("route_json")); result.append(item)
        return result

    def _ring_source_updates(self, owner: int, key: str, sources: Any) -> list[tuple[str, str]]:
        """Prepare all DID membership edits before one transaction writes them.

        A ring source is a direct ring-stage assignment, not number ownership.
        Hours, IVR, mailboxes, caller IDs and other desks are left intact.
        """
        import copy
        import json
        if not isinstance(sources, list) or any(not isinstance(value, str) for value in sources):
            raise ValueError("Ring sources must be a list of phone numbers")
        numbers = {row["number"]: row for row in self.list_numbers(owner) if row["active"]}
        if any(value not in numbers for value in sources):
            raise ValueError("Ring sources must be active numbers owned by this customer")
        selected = set(sources)
        flows = {row["phone_number"]: row for row in self.list_call_routes(owner)}
        groups = {str(row["id"]): row for row in self.list_groups(owner)}
        updates = []
        for number, row in numbers.items():
            flow = flows.get(number)
            route = copy.deepcopy(flow["route"] if flow else self.default_number_route([row["inbound_extension"]] if row.get("inbound_extension") else []))
            nodes = route["nodes"]
            present = False
            changed = False
            for node in nodes:
                kind = node.get("type")
                if kind not in {"extension", "ring_group", "simultaneous", "sequential"}:
                    continue
                members = ([node.get("extension")] if kind == "extension" else
                           list(node.get("extensions") or (groups.get(str(node.get("group_id"))) or {}).get("members") or []))
                if key not in members:
                    continue
                if number in selected:
                    present = present or node.get("enabled") is not False
                    continue
                changed = True
                node.pop("auto_expand", None)
                members = [member for member in members if member != key]
                if kind == "extension":
                    node.pop("extension", None)
                    node["type"] = "simultaneous"
                node.pop("group_id", None)  # A per-number override, not a global group edit.
                node.update(extensions=members, enabled=bool(members) and node.get("enabled") is not False, configured=True,
                            label="Ring assigned desks" if members else "No direct ring destinations")
            if number in selected and not present:
                # Adding a ring source joins an existing parallel stage, not a
                # new ordered step after the original desks have timed out.
                parallel = next((node for node in nodes if node.get("type") in {"simultaneous", "ring_group"} and node.get("enabled") is not False), None)
                if parallel is not None:
                    members = list(parallel.get("extensions") or (groups.get(str(parallel.get("group_id"))) or {}).get("members") or [])
                    parallel.pop("group_id", None)
                    parallel.pop("auto_expand", None)
                    parallel["extensions"] = list(dict.fromkeys([*members, key]))
                    changed = True
                    self._validate_route_nodes(route, owner, target_type="number", target=number)
                    updates.append((number, json.dumps(route, separators=(",", ":"))))
                    continue
                ring = {"type": "simultaneous", "extensions": [key], "timeout": 25,
                        "configured": True, "label": "Additional desk"}
                # Insert before a terminal fallback, without moving hours/IVR.
                index = next((i for i, node in enumerate(nodes) if node.get("type") in {"voicemail", "forward"}), len(nodes))
                nodes.insert(index, ring)
                changed = True
            if changed:
                self._validate_route_nodes(route, owner, target_type="number", target=number)
                updates.append((number, json.dumps(route, separators=(",", ":"))))
        return updates

    def _route_pin_updates(self, route):
        """Workflow PIN entry updates the same encrypted secret as extension settings.

        Blank means keep the existing PIN. Never echo/store new PINs in route JSON.
        Ownership and mailbox resolution must already have been validated.
        """
        updates = []
        for node in route.get("nodes") or []:
            if node.get("type") != "voicemail":
                continue
            pin = str(node.pop("pin", "") or "").strip()
            if not pin:
                continue
            if not re.fullmatch(r"[0-9]{4,10}", pin):
                raise ValueError("Mailbox PIN must contain 4 to 10 digits")
            row = self._extension_row(str(node.get("mailbox") or ""))
            if not row:
                raise ValueError("Voicemail mailbox not found")
            updates.append((self.encrypt(pin), row["id"]))
        return updates

    def save_routing_flow(self, owner_user_id: int, data: dict, target_type: str | None = None, target: str | None = None):
        import json
        owner_user_id = int(owner_user_id)
        target_type = str(target_type or data.get("target_type") or "").strip()
        target = str(target if target is not None else data.get("target") or "").strip()
        if target_type not in {"extension", "group"}:
            raise ValueError("Call flow target must be an extension or a group")
        if target_type == "extension":
            # `901` names the account's 901 - there is one, or the request is
            # refused - and a key names one line's extension exactly.
            target = self._resolve_flow_key(target, owner_user_id)
            if not any(row["key"] == target for row in self.list_extensions(owner_user_id)):
                raise ValueError("Extension is not owned by this customer")
        else:
            group = self.get_group(target, owner_user_id)
            if not group:
                raise ValueError("Group not found")
            target = str(group["id"])
        route = data.get("route")
        self._resolve_flow_nodes(route, owner_user_id)
        self._validate_route_nodes(route, owner_user_id, target_type=target_type, target=target)
        source_updates = self._ring_source_updates(owner_user_id, target, data["ring_sources"]) if target_type == "extension" and "ring_sources" in data else []
        pin_updates = self._route_pin_updates(route)
        payload = json.dumps(route, separators=(",", ":"))
        default_name = "Extension call flow" if target_type == "extension" else "Group call flow"
        with self._connect() as db:
            for encrypted_pin, extension_id in pin_updates:
                db.execute("UPDATE extensions SET voicemail_pin_enc=? WHERE id=?", (encrypted_pin, extension_id))
            for number, route_payload in source_updates:
                found = db.execute("SELECT id FROM call_routes WHERE owner_user_id=? AND phone_number=?", (owner_user_id, number)).fetchone()
                if found:
                    db.execute("UPDATE call_routes SET route_json=?,updated_at=CURRENT_TIMESTAMP WHERE id=?", (route_payload, found["id"]))
                else:
                    db.execute("INSERT INTO call_routes(owner_user_id,phone_number,name,route_json,active) VALUES(?,?,?,?,1)", (owner_user_id, number, "Main call flow", route_payload))
            existing = db.execute(
                "SELECT id FROM routing_flows WHERE owner_user_id=? AND target_type=? AND target=?", (owner_user_id, target_type, target)
            ).fetchone()
            values = (str(data.get("name") or default_name)[:120], payload, int(bool(data.get("active", True))))
            if existing:
                db.execute("UPDATE routing_flows SET name=?,route_json=?,active=?,updated_at=CURRENT_TIMESTAMP WHERE id=?", (*values, existing["id"]))
                return existing["id"]
            return db.execute(
                "INSERT INTO routing_flows(owner_user_id,target_type,target,name,route_json,active) VALUES(?,?,?,?,?,?)",
                (owner_user_id, target_type, target, *values),
            ).lastrowid

    def delete_routing_flow(self, flow_id, owner_user_id: int | None = None):
        with self._connect() as db:
            where = " WHERE id=?" + (" AND owner_user_id=?" if owner_user_id is not None else "")
            params = (int(flow_id), int(owner_user_id)) if owner_user_id is not None else (int(flow_id),)
            cursor = db.execute(f"DELETE FROM routing_flows{where}", params)
            if cursor.rowcount == 0:
                raise ValueError("Call flow not found")

    def save_call_route(self, owner_user_id: int, data: dict):
        import json
        phone_number = str(data.get("phone_number", "")).strip()
        if not any(row["number"] == phone_number for row in self.list_numbers(int(owner_user_id))):
            raise ValueError("Phone number is not assigned to this customer")
        route = data.get("route")
        # The line's own flow is written in the customer's words - 101, 104 - and
        # stored as that line's keys, so it keeps ringing this line's desks.
        self._resolve_flow_nodes(route, int(owner_user_id), phone_number)
        self._validate_route_nodes(route, int(owner_user_id), target_type="number", target=phone_number)
        pin_updates = self._route_pin_updates(route)
        payload = json.dumps(route, separators=(",", ":"))
        with self._connect() as db:
            for encrypted_pin, extension_id in pin_updates:
                db.execute("UPDATE extensions SET voicemail_pin_enc=? WHERE id=?", (encrypted_pin, extension_id))
            existing = db.execute("SELECT id,owner_user_id FROM call_routes WHERE phone_number=?", (phone_number,)).fetchone()
            if existing and existing["owner_user_id"] != int(owner_user_id):
                raise ValueError("Call route belongs to another customer")
            if existing:
                db.execute("UPDATE call_routes SET name=?,route_json=?,active=?,updated_at=CURRENT_TIMESTAMP WHERE id=?", (str(data.get("name", "Main call flow"))[:120], payload, int(bool(data.get("active", True))), existing["id"]))
                return existing["id"]
            return db.execute("INSERT INTO call_routes(owner_user_id,phone_number,name,route_json,active) VALUES(?,?,?,?,?)", (int(owner_user_id), phone_number, str(data.get("name", "Main call flow"))[:120], payload, int(bool(data.get("active", True))))).lastrowid
