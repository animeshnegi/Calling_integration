""" Call routes, IVR, groups and inbound/desk plans. """
from __future__ import annotations

import json
import re

from datetime import datetime
from typing import Any

from .admin_helpers import extension_digits, extension_key, extension_scope

class SettingsRoutingMixin:
    def list_call_routes(self, owner_user_id: int | None = None):
        import json
        with self._connect() as db:
            where = " WHERE owner_user_id=?" if owner_user_id is not None else ""
            params = (int(owner_user_id),) if owner_user_id is not None else ()
            rows = db.execute(f"SELECT id,owner_user_id,phone_number,name,route_json,active,created_at,updated_at FROM call_routes{where} ORDER BY name", params).fetchall()
        result = []
        for row in rows:
            item = dict(row); item["route"] = json.loads(item.pop("route_json")); result.append(item)
        return result

    ROUTE_NODE_TYPES = {
        "incoming", "simultaneous", "sequential", "ring_group", "business_hours",
        "after_hours", "extension", "voicemail", "forward", "ivr",
    }

    # The menu a caller can be given, and the sound each voice plays. A voice is
    # a recorded prompt set: the media below must exist on the deployment (or be
    # produced by whatever text-to-speech engine it runs), and the console shows
    # the operator's own text beside it whatever the audio was made from.
    IVR_DEFAULT_PROMPT = "Welcome to EngineerIP. Please enter the extension you wish to reach."
    IVR_VOICES = (
        {"id": "platform", "label": "English (US) - platform voice", "media": "custom/ivr-welcome"},
        {"id": "en-gb", "label": "English (UK)", "media": "custom/ivr-welcome-en-gb"},
        {"id": "es-us", "label": "Espanol (US)", "media": "custom/ivr-welcome-es-us"},
        {"id": "fr-ca", "label": "Francais (Canada)", "media": "custom/ivr-welcome-fr-ca"},
    )
    # One extension has nothing to choose from; more than five is a directory.
    IVR_AUTO_ABOVE = 5

    def ivr_voices(self) -> list[dict]:
        return [dict(row) for row in self.IVR_VOICES]

    def ivr_voice(self, voice_id: str) -> dict:
        return next((dict(row) for row in self.IVR_VOICES if row["id"] == str(voice_id)), dict(self.IVR_VOICES[0]))

    @classmethod
    def auto_ivr_wanted(cls, active_extensions: int) -> bool:
        """The operator's rule: never with a single extension, always past five,
        and the customer's own decision in between."""
        return int(active_extensions) > cls.IVR_AUTO_ABOVE

    def default_ivr_node(self) -> dict:
        return {
            "type": "ivr", "prompt": self.IVR_DEFAULT_PROMPT, "voice": "platform",
            "input_timeout": 6, "attempts": 2, "fallback": "",
            # Single-key mappings ("press 1 for the front desk"). Empty means
            # the classic menu: the caller types the full extension number.
            "keys": [],
            "label": "Enter an extension", "configured": True,
        }

    def _validate_route_nodes(self, route: dict, owner_user_id: int, target_type: str = "number", target: str = "") -> None:
        """One validator for every kind of call flow.

        Ring destinations must be extensions the customer owns, and a step that
        names a saved group must belong to that customer with members drawn from
        the group, so a flow can never ring somebody else's phone. Explicit keys
        may ring another primary line's desk within this customer; bare digits
        still resolve on the dialed line. Sharing never changes desk ownership.
        """
        if not isinstance(route, dict) or not isinstance(route.get("nodes"), list) or len(route["nodes"]) > 100:
            raise ValueError("Call route must contain a nodes array with at most 100 nodes")
        # The step is usable the moment it is dropped in: text, voice, waits and
        # attempts all have a working default, and editing is what changes them.
        for node in route["nodes"]:
            if isinstance(node, dict) and node.get("type") == "ivr":
                default = self.default_ivr_node()
                node["prompt"] = str(node.get("prompt") or "").strip()[:400] or default["prompt"]
                node["voice"] = str(node.get("voice") or default["voice"])
                node["input_timeout"] = int(node.get("input_timeout") or default["input_timeout"])
                node["attempts"] = int(node.get("attempts") or default["attempts"])
                node["fallback"] = str(node.get("fallback") or "")
                node["label"] = str(node.get("label") or default["label"])[:120]
        if any(not isinstance(node, dict) or node.get("type") not in self.ROUTE_NODE_TYPES for node in route["nodes"]):
            raise ValueError("Call route contains an unsupported node")
        # A desk's flow is its no-answer policy: ring the desk, then take a
        # message or forward an unanswered call. Menus and hours belong to the
        # journey of the number, not to the desk's no-answer policy.
        if target_type == "extension":
            desk_kinds = {"extension", "voicemail", "forward"}
            offenders = sorted({str(node.get("type")) for node in route["nodes"] if str(node.get("type")) not in desk_kinds})
            if offenders:
                raise ValueError(
                    "A desk flow can only ring, take voicemail or forward unanswered calls - "
                    f"move {', '.join(offenders)} to the main number's journey"
                )
        if target_type == "extension":
            policies = [node for node in route["nodes"] if "no_answer" in node]
            if policies:
                policy = policies[0]
                rest = [node for node in route["nodes"] if node is not policy]
                action = policy.get("no_answer")
                if len(policies) != 1 or policy.get("type") != "extension" or policy.get("extension") != target:
                    raise ValueError("Call handling must start with this extension's device")
                expected = {"voicemail": "voicemail", "extension": "extension", "forward": "forward"}.get(action)
                if (action == "hangup" and rest) or (action != "hangup" and (len(rest) != 1 or rest[0].get("type") != expected)):
                    raise ValueError("Choose exactly one no-answer action")
                if action == "extension" and rest[0].get("extension") == target:
                    raise ValueError("An unanswered call cannot forward to the same extension")
                if action == "voicemail" and (rest[0].get("mailbox") != target or rest[0].get("enabled") is False):
                    raise ValueError("Desk voicemail must use its own enabled mailbox")
        for node in route["nodes"]:
            if not isinstance(node, dict) or node.get("type") != "ivr":
                continue
            seen = set()
            for entry in node.get("keys") or []:
                if not isinstance(entry, dict):
                    raise ValueError("An IVR key mapping must be a key and a destination")
                key = str(entry.get("key") or "").strip()
                if not key.isdigit() or len(key) != 1 or key in seen:
                    raise ValueError("IVR keys must be single digits, each used once")
                seen.add(key)
                if not str(entry.get("target") or "").strip():
                    raise ValueError("An IVR key mapping needs a destination")
        owner_id = int(owner_user_id)
        # Explicit keys may name any desk of this customer. Bare digits are
        # still resolved on the dialed line; sharing a desk never renames it.
        owned_extensions = {row["key"] for row in self.list_extensions(owner_id)}
        owned_groups = {str(row["id"]): set(row["members"]) for row in self.list_groups(owner_id)}
        for node in route["nodes"]:
            node_type = node["type"]
            if node_type in {"simultaneous", "sequential", "ring_group"}:
                destinations = node.get("extensions")
                if not isinstance(destinations, list) or (not destinations and node.get("enabled") is not False) or any(str(ext) not in owned_extensions for ext in destinations):
                    raise ValueError("Ring destinations must be extensions owned by this customer")
                if not 5 <= int(node.get("timeout", 0)) <= 120:
                    raise ValueError("Ring timeout must be between 5 and 120 seconds")
                group_id = str(node.get("group_id") or "")
                if group_id:
                    if group_id not in owned_groups:
                        raise ValueError("Ring group is not owned by this customer")
                    if any(str(ext) not in owned_groups[group_id] for ext in destinations):
                        raise ValueError("Ring destinations must come from the selected group")
            elif node_type == "extension":
                if str(node.get("extension", "")) not in owned_extensions:
                    raise ValueError("Route extension is not owned by this customer")
                if "ring_enabled" in node and not isinstance(node["ring_enabled"], bool):
                    raise ValueError("Ring device must be yes or no")
                if "timeout" in node and not 5 <= int(node["timeout"]) <= 120:
                    raise ValueError("Ring timeout must be between 5 and 120 seconds")
                if node.get("no_answer") not in (None, "voicemail", "extension", "forward", "hangup"):
                    raise ValueError("Unknown no-answer action")
            elif node_type == "voicemail" and str(node.get("mailbox", "")) not in owned_extensions:
                raise ValueError("Voicemail mailbox is not owned by this customer")
            elif node_type == "forward":
                if not re.fullmatch(r"\+[1-9][0-9]{7,14}", str(node.get("phone", ""))):
                    raise ValueError("Forwarding destination must use E.164 format")
                if not 5 <= int(node.get("timeout", 0)) <= 120:
                    raise ValueError("Forward timeout must be between 5 and 120 seconds")
            elif node_type == "ivr":
                # A menu asks for an extension that exists, and where it lands
                # when nobody enters one must be this customer's too.
                if len(str(node.get("prompt") or "")) > 400:
                    raise ValueError("IVR prompt must be 400 characters or fewer")
                if str(node.get("voice") or "platform") not in {row["id"] for row in self.IVR_VOICES}:
                    raise ValueError("Unknown IVR voice")
                if not 2 <= int(node.get("input_timeout", 0)) <= 30:
                    raise ValueError("IVR input timeout must be between 2 and 30 seconds")
                if not 1 <= int(node.get("attempts", 0)) <= 5:
                    raise ValueError("IVR attempts must be between 1 and 5")
                if any(str(entry.get("target") or "") not in owned_extensions for entry in (node.get("keys") or [])):
                    raise ValueError("IVR destinations must be extensions owned by this customer")
                fallback = str(node.get("fallback") or "")
                if fallback and fallback not in owned_extensions:
                    raise ValueError("IVR fallback must be an extension owned by this customer")
            elif node_type == "business_hours":
                if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", str(node.get("start", ""))) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", str(node.get("end", ""))):
                    raise ValueError("Business hours must include valid opening and closing times")
                days = node.get("days")
                if not isinstance(days, list) or not days or any(int(day) not in range(1, 8) for day in days):
                    raise ValueError("Business hours must include valid weekdays")

    def _resolve_flow_key(self, value: Any, owner_user_id: int, number: str = "") -> str:
        """The extension key a dial-plan entry means.

        The customer types `104`; the plan stores the 104 that belongs to the
        line the flow is on - `104@+13025550001` - which is what makes the entry
        reach the right desk even when another of the account's lines has a 104
        of its own. A value that is already a key is kept as written.
        """
        value = str(value or "").strip()
        if not value or extension_scope(value):
            return value
        if not value.isdigit():
            return value
        if number:
            return self.extension_key_for(number, value, owner_user_id) or value
        key = self.extension_key_for_digits(value, owner_user_id)
        if key:
            return key
        matches = [row for row in self.list_extensions(owner_user_id) if row["digits"] == value]
        if len(matches) > 1:
            raise ValueError(
                f"Extension {value} is on more than one number: pick the extension on the number this flow belongs to"
            )
        return value

    def _resolve_flow_nodes(self, route, owner_user_id: int, number: str = "") -> None:
        """Store every destination of a call flow as the extension key it names."""
        nodes = (route or {}).get("nodes") if isinstance(route, dict) else None
        for node in nodes or []:
            if not isinstance(node, dict):
                continue
            if isinstance(node.get("extensions"), list):
                node["extensions"] = [
                    self._resolve_flow_key(ext, owner_user_id, number) if str(ext or "").strip() else ext
                    for ext in node["extensions"]
                ]
            for field in ("extension", "mailbox", "fallback"):
                if str(node.get(field) or "").strip():
                    node[field] = self._resolve_flow_key(node[field], owner_user_id, number)
            if isinstance(node.get("keys"), list):
                for entry in node["keys"]:
                    if isinstance(entry, dict) and str(entry.get("target") or "").strip():
                        entry["target"] = self._resolve_flow_key(entry["target"], owner_user_id, number)

    def list_groups(self, owner_user_id: int | None = None):
        with self._connect() as db:
            where = " WHERE owner_user_id=?" if owner_user_id is not None else ""
            rows = db.execute(
                f"SELECT id,owner_user_id,name,members,timeout,active,created_at,updated_at FROM extension_groups{where} ORDER BY name",
                (int(owner_user_id),) if owner_user_id is not None else (),
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["members"] = [ext for ext in str(item["members"] or "").split(",") if ext]
            result.append(item)
        return result

    def get_group(self, group_id, owner_user_id: int | None = None):
        return next(
            (group for group in self.list_groups(owner_user_id) if str(group["id"]) == str(group_id)),
            None,
        )

    def save_group(self, data: dict, owner_user_id: int):
        """A group is a named set of the customer's extensions: ring them together,
        and give the group its own call flow."""
        owner_user_id = int(owner_user_id)
        group_id = int(data["id"]) if str(data.get("id", "")).isdigit() else None
        name = str(data.get("name", "")).strip()
        if not 2 <= len(name) <= 80 or any(char in name for char in "\r\n;"):
            raise ValueError("Group name must be 2 to 80 characters")
        owned = {row["key"] for row in self.list_extensions(owner_user_id)}
        members = [str(ext).strip() for ext in (data.get("members") or [])]
        members = [self._resolve_flow_key(ext, owner_user_id) for ext in members]
        members = [ext for index, ext in enumerate(members) if ext and ext not in members[:index]]
        if any(ext not in owned for ext in members):
            raise ValueError("Group members must be extensions owned by this customer")
        try:
            timeout = min(120, max(5, int(data.get("timeout", 25))))
        except (TypeError, ValueError) as exc:
            raise ValueError("Ring timeout must be between 5 and 120 seconds") from exc
        with self._connect() as db:
            if db.execute(
                "SELECT id FROM extension_groups WHERE owner_user_id=? AND name=? AND id IS NOT ?", (owner_user_id, name, group_id)
            ).fetchone():
                raise ValueError("A group with this name already exists")
            if group_id:
                existing = db.execute("SELECT id FROM extension_groups WHERE id=? AND owner_user_id=?", (group_id, owner_user_id)).fetchone()
                if not existing:
                    raise ValueError("Group not found")
                db.execute(
                    "UPDATE extension_groups SET name=?,members=?,timeout=?,active=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                    (name, ",".join(members), timeout, int(bool(data.get("active", True))), group_id),
                )
                return group_id
            return db.execute(
                "INSERT INTO extension_groups(owner_user_id,name,members,timeout,active) VALUES(?,?,?,?,?)",
                (owner_user_id, name, ",".join(members), timeout, int(bool(data.get("active", True)))),
            ).lastrowid

    def delete_group(self, group_id, owner_user_id: int | None = None):
        """Deleting a group also removes the flow that was written for it; the
        member extensions themselves are untouched."""
        with self._connect() as db:
            where = " WHERE id=?" + (" AND owner_user_id=?" if owner_user_id is not None else "")
            params = (int(group_id), int(owner_user_id)) if owner_user_id is not None else (int(group_id),)
            row = db.execute(f"SELECT owner_user_id FROM extension_groups{where}", params).fetchone()
            if not row:
                raise ValueError("Group not found")
            db.execute("DELETE FROM routing_flows WHERE owner_user_id=? AND target_type='group' AND target=?", (row["owner_user_id"], str(group_id)))
            db.execute("DELETE FROM extension_groups WHERE id=?", (int(group_id),))

    def number_flow_anchor(self, number: str) -> str:
        """An owned PBX context for a shared DID without a primary desk.

        This is not an implicit ring assignment. Only an explicitly saved number
        journey gets an anchor, and its plan still decides which devices ring.
        """
        row = next((row for row in self.list_numbers() if row["number"] == number), None)
        owner = (row or {}).get("owner_user_id")
        if owner is None:
            return ""
        flow = next((flow for flow in self.list_call_routes(int(owner)) if flow["phone_number"] == number), None)
        if not flow:
            return ""
        allowed = [row["key"] for row in self.list_extensions(int(owner)) if row["active"]]
        for node in (flow.get("route") or {}).get("nodes") or []:
            candidates = [*node.get("extensions", []), node.get("extension"), node.get("mailbox")]
            candidates += [entry.get("target") for entry in (node.get("keys") or [])]
            for key in candidates:
                if key in allowed:
                    return key
        return allowed[0] if allowed else ""

    def inbound_plan(self, number: str, fallback_extension: str = "") -> dict:
        """Decide what rings when a DID is called, and what happens if nobody answers.

        This is the one place the stored flow is turned into a call plan, so the
        engine and the builder can never drift apart. A number without a stored
        flow keeps the legacy behaviour: ring its extension, and honour that
        extension's voicemail switch.
        """
        number = str(number or "").strip()
        row = next((item for item in self.list_numbers() if item["number"] == number), None)
        extension = str((row or {}).get("inbound_extension") or fallback_extension or "").strip()
        owner = (row or {}).get("owner_user_id")
        flow = None
        if owner is not None:
            flow = next((item for item in self.list_call_routes(int(owner)) if item["phone_number"] == number and item.get("active", True)), None)
        if not flow:
            # The legacy path: no designed flow, so the number rings the
            # extension it points at. The link holds the dialled digits, which
            # are read against this very number, so 101 means this line's 101.
            key = self.extension_key_for(number, extension, int(owner) if owner is not None else None) if extension else ""
            return self.apply_desk_handling(
                {"destinations": [key] if key else [], "timeout": 30, "voicemail": "", "forward": "", "outside_hours": False},
                [key] if key else [], number, owner,
            )
        nodes = [node for node in ((flow.get("route") or {}).get("nodes") or []) if isinstance(node, dict)]
        # Journey steps once lived on every desk's flow, and customers put the
        # line's greeting there - which is why "the IVR and voicemail do not
        # work": the engine reads the number's journey while the desk held the
        # steps. Until they are moved to the main line where they belong, the
        # desk the line answers with fills in the journey its number flow still
        # leaves silent. A journey configured on the number always wins.
        journey_kinds = {"ivr", "business_hours", "voicemail", "forward"}
        if owner is not None and extension and not any(str(node.get("type")) in journey_kinds for node in nodes):
            desk_flow = next(
                (item for item in self.list_routing_flows(int(owner), target_type="extension")
                 if str(item.get("target")) == str(extension) and item.get("active", True)),
                None,
            )
            desk_nodes = ((desk_flow or {}).get("route") or {}).get("nodes") or []
            legacy_journey = any(isinstance(node, dict) and node.get("type") in {"ivr", "business_hours"} for node in desk_nodes)
            desk_journey = [node for node in desk_nodes if isinstance(node, dict) and node.get("type") in journey_kinds] if legacy_journey else []
            if desk_journey:
                nodes = [*desk_journey, *nodes]
        # A flow that carries a menu asks the caller for an extension instead of
        # ringing anybody; whatever the flow says besides that step is where an
        # unanswered or invalid entry goes.
        ivr_node = next((node for node in nodes if str(node.get("type")) == "ivr" and node.get("enabled") is not False), None)
        if ivr_node is not None and not self._plan_nodes(nodes, owner, extension, number).get("outside_hours"):
            answer = self._ivr_answer_plan(ivr_node, owner, extension, nodes, number)
            if answer is not None:
                return answer
        plan = self._plan_nodes(nodes, owner, extension, number)
        considered = list(plan.get("destinations") or [])
        return self.apply_desk_handling(plan, considered, number, owner)

    def _voicemail_key(self, number: str, value: str, owner) -> str:
        """The extension key a voicemail step names on one number.

        The canvas stores keys (`101@+13025550001`), but a plan may also meet
        bare digits or a mailbox spelling. Whatever the spelling, the mailbox
        the engine must reach is this line's own - a "101" is never another
        line's 101 - so digits are resolved against the number before use.
        """
        value = str(value or "").strip()
        if not value:
            return ""
        if "@" in value:
            return value
        if number:
            resolved = self.extension_key_for(number, value, int(owner) if owner is not None else None)
            if resolved:
                return resolved
        return value

    def _desk_handling(self, keys: list[str], number: str, owner) -> dict:
        """What each rung desk asks for beyond the journey: how long it rings,
        and where an unanswered call is handed if it says so.

        The desk's flow is a small, ordered thing - ring the desk, optionally
        hand an unanswered call to another desk, then the mailbox - so the
        chain is read in that order and offered as the call's next step only
        after everything already rung has died unanswered.
        """
        timeouts: dict[str, int] = {}
        fallbacks: list[str] = []
        fallback_timeouts: dict[str, int] = {}
        disabled: list[str] = []
        forward, forward_timeout = "", 25
        allowed = {
            item["key"] for item in self.list_extensions(int(owner))
            if item["active"]
        } if owner is not None else set()
        for key in keys:
            flow = next(
                (item for item in self.list_routing_flows(int(owner) if owner is not None else None, target_type="extension")
                 if str(item.get("target")) == str(key) and item.get("active", True)),
                None,
            )
            for node in ((flow or {}).get("route") or {}).get("nodes") or []:
                if not isinstance(node, dict) or node.get("enabled") is False:
                    continue
                kind = str(node.get("type"))
                if kind == "extension" and str(node.get("extension") or "") == str(key):
                    if node.get("ring_enabled") is False:
                        disabled.append(str(key))
                    if str(node.get("timeout") or "").isdigit():
                        timeouts[str(key)] = max(5, min(120, int(node["timeout"])))
                elif kind == "extension":
                    value = str(node.get("extension") or "")
                    if value and value in allowed and value not in fallbacks and value not in keys:
                        fallbacks.append(value)
                        fallback_timeouts[value] = max(5, min(120, int(node.get("timeout") or 25)))
                elif kind == "forward" and not forward:
                    forward = str(node.get("phone") or "")
                    forward_timeout = int(node.get("timeout") or 25)
        return {"timeouts": timeouts, "fallbacks": fallbacks, "fallback_timeouts": fallback_timeouts, "disabled": disabled,
                "forward": forward, "forward_timeout": forward_timeout}

    def apply_desk_handling(self, plan: dict, keys: list[str], number: str, owner) -> dict:
        """A desk's policy follows it onto every explicitly assigned incoming line.

        Number-level fallback wins when configured. When several desks ring,
        the first selected desk supplies the shared no-answer ending; no
        recursive forwarding chain is followed.
        """
        handling = self._desk_handling(keys, number, owner)
        plan["destinations"] = [key for key in plan.get("destinations", []) if key not in handling["disabled"]]
        # Both limits are meaningful: the shorter number/desk limit wins.
        existing = plan.get("timeouts") or {}
        ceiling = int(plan.get("timeout") or 30)
        plan["timeouts"] = {
            key: min(int(existing.get(key, ceiling)), int(handling["timeouts"].get(key, ceiling)))
            for key in keys
        }
        for stage in plan.get("ring_stages") or []:
            stage["destinations"] = [key for key in stage["destinations"] if key not in handling["disabled"]]
            stage["timeouts"] = {
                key: min(int(stage["timeout"]), int(handling["timeouts"].get(key, stage["timeout"])))
                for key in stage["destinations"]
            }
        ending = self._desk_handling(keys[:1], number, owner)
        plan["fallbacks"] = ending["fallbacks"]
        plan["fallback_timeouts"] = ending["fallback_timeouts"]
        if not plan.get("voicemail") and not plan.get("forward"):
            plan["voicemail"] = self._desk_voicemail(number, keys[0], owner) if keys else ""
            if not plan.get("voicemail"):
                plan["forward"] = ending["forward"]
                plan["forward_timeout"] = ending["forward_timeout"]
        return plan

    def selected_desk_plan(self, extension: str, number: str, owner) -> dict:
        """After IVR selection, only that desk's own no-answer policy applies."""
        timeout = self._desk_handling([extension], number, owner)["timeouts"].get(extension, 25)
        return self.apply_desk_handling(
            {"destinations": [extension], "timeout": timeout, "voicemail": "", "forward": "", "outside_hours": False},
            [extension], number, owner,
        )

    def _desk_voicemail(self, number: str, extension: str, owner) -> str:
        """The mailbox of the desk the line answers with, when the flow is silent.

        A desk's own flow is its no-answer policy - ring the desk, then its
        voicemail - and its voicemail switch means the same thing. When the
        number's journey never names a mailbox, that desk's is where a call
        that rang out dies; without this the call simply evaporates.
        """
        if not extension:
            return ""
        key = str(extension) if extension_scope(extension) else (self.extension_key_for(number, extension, int(owner) if owner is not None else None) if number else str(extension))
        if not key:
            return ""
        owner_id = int(owner) if owner is not None else None
        flow = next(
            (item for item in self.list_routing_flows(owner_id, target_type="extension") if item["target"] == key and item.get("active", True)),
            None,
        )
        nodes = ((flow or {}).get("route") or {}).get("nodes") or []
        policy = next((node for node in nodes if node.get("type") == "extension" and node.get("extension") == key and "no_answer" in node), None)
        if policy and policy["no_answer"] != "voicemail":
            return ""
        for node in nodes:
            if isinstance(node, dict) and str(node.get("type")) == "voicemail" and node.get("enabled") is not False:
                return self._voicemail_key(number, str(node.get("mailbox") or key), owner)
        return key if self.extension_voicemail_enabled(key) and not policy else ""

    def _ivr_answer_plan(self, node: dict, owner, extension: str, nodes: list[dict], number: str = "") -> dict | None:
        """What happens when the caller is asked to enter an extension.

        The menu itself - prompt, voice, how long to wait, how many times to ask
        - plus everything else the flow says, kept as the fallback plan so a
        caller who enters nothing still lands where the customer designed.
        """
        if owner is None:
            return None
        voice = self.ivr_voice(str(node.get("voice") or "platform"))
        active = {row["key"] for row in self.list_extensions(int(owner)) if row["active"]}
        company_keys = set(active)
        if number:
            # A menu on one line asks for that line's extensions, so "104" is
            # this number's 104 rather than a device on another number.
            active &= set(self.scoped_extension_keys(number, int(owner)))
        allowed = active
        fallback = str(node.get("fallback") or "")
        tail = self._plan_nodes([item for item in nodes if item is not node], owner, extension, number)
        return {
            "kind": "ivr",
            "destinations": [],
            "extensions": sorted(allowed),
            "prompt": str(node.get("prompt") or self.IVR_DEFAULT_PROMPT),
            "voice": voice["id"], "voice_label": voice["label"], "media": f"sound:{voice['media']}",
            "input_timeout": int(node.get("input_timeout") or 6),
            "attempts": int(node.get("attempts") or 2),
            "key_map": {
                str(entry.get("key")): str(entry.get("target"))
                for entry in (node.get("keys") or [])
                if isinstance(entry, dict) and str(entry.get("target")) in company_keys
            },
            "fallback": fallback if fallback in company_keys else "",
            "fallback_destinations": list(tail.get("destinations") or []),
            "fallback_stages": tail.get("ring_stages") or [],
            "voicemail": tail.get("voicemail") or "",
            "timeout": int(tail.get("timeout") or 30),
            "forward": tail.get("forward") or "",
            "outside_hours": bool(tail.get("outside_hours")),
            "timeouts": tail.get("timeouts") or {},
            "fallbacks": list(tail.get("fallbacks") or []),
            "fallback_timeouts": tail.get("fallback_timeouts") or {},
            "forward_timeout": int(tail.get("forward_timeout") or 25),
        }

    def _plan_nodes(self, nodes: list[dict], owner, extension: str, number: str = "") -> dict:
        """The planner's body: turn a list of steps into what the engine dials."""
        allowed = {
            item["key"] for item in self.list_extensions(int(owner))
            if item["active"]
        } if owner is not None else set()
        groups = {str(item["id"]): item for item in self.list_groups(int(owner))} if owner is not None else {}
        now = datetime.now()
        # Hours gate the whole journey regardless of the tile's position.
        hours = next((node for node in nodes if node.get("type") == "business_hours" and node.get("enabled") is not False), None)
        if hours is not None:
            nodes = [hours, *[node for node in nodes if node is not hours]]
        open_now, seen_hours = False, False
        destinations, timeout, voicemail, forward, forward_timeout = [], 30, "", "", 25
        timeouts: dict[str, int] = {}
        ring_stages: list[dict] = []
        for node in nodes:
            if not isinstance(node, dict):
                continue
            kind = str(node.get("type") or "")
            if node.get("enabled") is False:
                continue
            if kind == "business_hours" and not seen_hours:
                seen_hours = True
                days = [int(day) for day in (node.get("days") or []) if str(day).isdigit()]
                start, end = str(node.get("start") or "09:00"), str(node.get("end") or "17:00")
                weekday = now.isoweekday()
                clock = now.strftime("%H:%M")
                if start > end:  # An overnight shift belongs to its opening day.
                    previous_day = (weekday - 2) % 7 + 1
                    open_now = ((not days or weekday in days) and clock >= start) or ((not days or previous_day in days) and clock < end)
                else:
                    open_now = (not days or weekday in days) and start <= clock < end
                continue
            if seen_hours and not open_now:
                # Outside business hours only a terminal step applies; ringing
                # steps are skipped so the caller is not sent to an empty office.
                if kind == "voicemail" and not voicemail:
                    voicemail = self._voicemail_key(number, str(node.get("mailbox") or ""), owner)
                elif kind == "forward" and not forward:
                    forward = str(node.get("phone") or "")
                    forward_timeout = max(5, min(120, int(node.get("timeout") or 25)))
                continue
            if kind in {"ring_group", "simultaneous", "sequential"}:
                members = [str(value) for value in (node.get("extensions") or [])]
                group = groups.get(str(node.get("group_id") or ""))
                if group and "extensions" not in node:
                    members = [str(value) for value in (group.get("members") or [])]
                members = list(dict.fromkeys(value for value in members if value in allowed))
                destinations.extend(members)
                stage_timeout = max(5, min(120, int(node.get("timeout") or (group or {}).get("timeout") or 25)))
                timeout = stage_timeout
                batches = [[key] for key in members] if kind == "sequential" else [members]
                ring_stages.extend({"destinations": batch, "timeout": stage_timeout} for batch in batches if batch)
            elif kind == "extension":
                value = str(node.get("extension") or "")
                if value and value in allowed:
                    destinations.append(value)
                    # A desk says how long it rings: its own step carries the
                    # seconds, and the leg is rung for exactly that long.
                    if str(node.get("timeout") or "").isdigit():
                        timeouts[value] = max(5, min(120, int(node["timeout"])))
                    ring_stages.append({"destinations": [value], "timeout": timeouts.get(value, 25)})
            elif kind == "voicemail" and not voicemail and node.get("enabled") is not False:
                voicemail = self._voicemail_key(number, str(node.get("mailbox") or ""), owner)
            elif kind == "forward" and not forward:
                forward = str(node.get("phone") or "")
                if str(node.get("timeout") or "").isdigit():
                    forward_timeout = max(5, min(120, int(node["timeout"])))
        # Destinations are unique for policy lookup; stages retain execution order.
        unique = list(dict.fromkeys(destinations))
        has_ring = any(node.get("type") in {"extension", "simultaneous", "sequential", "ring_group"} for node in nodes)
        if not unique and not voicemail and not forward and extension and not has_ring and not (seen_hours and not open_now):
            unique = [extension] if extension in allowed else []
            ring_stages = [{"destinations": unique, "timeout": timeout}] if unique else []
        return {
            "destinations": unique, "timeout": timeout, "voicemail": voicemail,
            "ring_stages": ring_stages,
            "forward": forward, "forward_timeout": forward_timeout,
            "timeouts": {key: timeouts[key] for key in unique if key in timeouts},
            "outside_hours": bool(seen_hours and not open_now),
        }

    @staticmethod
    def default_number_route(destinations, voicemail: str = "") -> dict:
        """The flow a number starts with: ring the device(s), and if nobody picks
        up the call simply ends. Expressed with the same node shapes the routing
        canvas edits, so the customer can extend it later (hours, voicemail, ...)."""
        members = [str(ext) for ext in (destinations if isinstance(destinations, (list, tuple, set)) else [destinations])]
        if not members:
            return {"nodes": []}
        first = extension_digits(members[0])
        label = f"Ring extension {first} for 25s" if len(members) == 1 else f"Ring {len(members)} devices for 25s"
        nodes = [{
            "type": "ring_group", "extensions": members, "timeout": 25,
            "label": label, "configured": True, "auto_expand": True,
        }]
        if voicemail:
            nodes.append({"type": "voicemail", "mailbox": str(voicemail), "label": f"Voicemail {extension_digits(voicemail)}", "configured": True})
        return {"nodes": nodes}

    @staticmethod
    def default_extension_route(extension: str, voicemail: bool = False) -> dict:
        """The flow a new extension starts with: ring that extension, and if nobody
        picks up the call ends (voicemail is added only when it is switched on).

        The extension is named by its key, so the flow keeps meaning the right
        device even when another line has an extension with the same digits.
        """
        extension = str(extension)
        nodes = [{
            "type": "extension", "extension": extension, "timeout": 25,
            "label": f"Ring extension {extension_digits(extension)}", "configured": True,
        }]
        if voicemail:
            nodes.append({
                "type": "voicemail", "mailbox": extension, "enabled": True,
                "label": f"Voicemail {extension_digits(extension)}", "configured": True,
            })
        return {"nodes": nodes}

    def extension_voicemail_enabled(self, extension: str) -> bool:
        row = self._extension_row(extension)
        return bool(row and row.get("voicemail_enabled"))

    def sync_auto_ivr(self, owner_user_id: int) -> list[str]:
        """Give every main line a menu once a customer passes five extensions.

        The operator's rule, in one place: one extension never gets a menu, past
        five every main number's journey gains it, and in between it stays the
        customer's own choice from the palette. Nothing is ever removed - a menu
        a customer configured is theirs, and a desk never carries one.
        """
        owner_user_id = int(owner_user_id)
        active = [row for row in self.list_extensions(owner_user_id) if row["active"]]
        if not self.auto_ivr_wanted(len(active)):
            return []
        menu = self.default_ivr_node()
        added = []
        # The menu belongs to the journey that answers the line. A desk's own
        # flow is its no-answer policy - ring the desk, then its voicemail - so
        # a menu is never dropped onto a desk or a ring group.
        for flow in self.list_call_routes(owner_user_id):
            nodes = (flow.get("route") or {}).get("nodes") or []
            if any(str(node.get("type")) == "ivr" for node in nodes if isinstance(node, dict)):
                continue
            self.save_call_route(owner_user_id, {
                "phone_number": flow["phone_number"], "name": flow.get("name") or "Main call flow",
                "route": {"nodes": [*[node for node in nodes if node.get("type") == "business_hours"], dict(menu), *[node for node in nodes if node.get("type") != "business_hours"]]}, "active": bool(flow.get("active", True)),
            })
            added.append(f"number {flow['phone_number']}")
        return added

    def ensure_extension_flow(self, owner_user_id: int, extension: str, voicemail: bool = False) -> bool:
        """Write the default flow for an extension that does not have one yet."""
        owner_user_id, extension = int(owner_user_id), str(extension)
        if any(
            flow["target_type"] == "extension" and flow["target"] == extension
            for flow in self.list_routing_flows(owner_user_id, target_type="extension")
        ):
            return False
        self.save_routing_flow(
            owner_user_id,
            {"name": "Extension call flow", "route": self.default_extension_route(extension, voicemail), "active": True},
            target_type="extension", target=extension,
        )
        return True

    def provision_number(self, owner_user_id: int, number: str, description: str = "", actor_user_id: int | None = None) -> dict:
        """Give a newly assigned number everything it needs to work.

        One call creates the extension, its SIP credentials, the DID link (so
        inbound calls actually ring), the default caller ID and both default call
        flows: one for the number and one for the extension. Every piece then
        stays editable - nothing here is a one-way door.
        """
        owner_user_id, number = int(owner_user_id), str(number).strip()
        with self._connect() as db:
            customer = db.execute(
                "SELECT id,username,company_name FROM admin_users WHERE id=? AND role='user' AND active=1", (owner_user_id,)
            ).fetchone()
        if not customer:
            raise ValueError("Customer account is not active")
        assigned = next((row for row in self.list_numbers(owner_user_id) if row["number"] == number), None)
        if not assigned:
            raise ValueError("Assign the number to this customer before provisioning it")
        if assigned.get("inbound_extension"):
            raise ValueError("This number already has an inbound extension")

        # Every number starts its own set at 101: that is the first device of the
        # line, and the number it belongs to is what makes 104 on it mean this
        # line's 104 rather than a device on another of the customer's numbers.
        extension = extension_key(self.next_extension_number(owner_user_id, number), number)
        display_name = (str(description).strip() or assigned.get("description") or f"{customer['company_name'] or customer['username']} main line")[:120]
        password = self.generate_sip_password()
        username = self.generate_sip_username(extension)
        self.save_extension({
            "extension": extension, "display_name": display_name, "sip_username": username, "sip_password": password,
            # Recording is the customer's opt-in per device, so a new line starts
            # with its own switch off; the platform switch is the administrator's
            # veto on top of that, never the reason a device records.
            "active": True, "recording_enabled": False,
        }, owner_user_id)

        # Link the DID to the new extension, carrying the existing billing and
        # carrier fields through untouched.
        self.save_number({
            "number": number, "provider": assigned.get("provider", ""),
            "description": assigned.get("description") or display_name,
            "inbound_extension": extension, "default_outbound": False, "active": True,
            "owner_user_id": owner_user_id,
            "monthly_price": (assigned.get("monthly_price_cents") or 500) / 100,
            "billing_cycle_day": assigned.get("billing_cycle_day") or 1,
            "billing_start": assigned.get("billing_start", ""), "discontinue_at": assigned.get("discontinue_at", ""),
        })
        device = next((item for item in self.list_sip_accounts(owner_user_id) if str(item.get("extension") or "") == extension and item["active"]), None)
        # The account's main line is the one its number-less devices and its
        # profile present; provisioning a second line must not move it. Every
        # line's own extensions already call out as that line, with the caller ID
        # of the phone number the call is on.
        has_default = any(row["default_outbound"] for row in self.list_numbers(owner_user_id))
        if not has_default:
            self.set_default_outbound_number(extension, number)

        # The line rings the device it was provisioned for. A customer's main line
        # additionally picks up every device they add later (sync_primary_flows),
        # while a number tied to one extension keeps ringing only that extension.
        # Nothing else is added: no answer means the call ends, which is the
        # default the customer starts from and can extend in the builder.
        self.save_call_route(owner_user_id, {
            "phone_number": number, "name": "Main call flow" if self.primary_number(owner_user_id) in ("", number) else "Number call flow",
            # The line's own flow rings its own extensions - its 101 today, and
            # every device the customer adds to this number later (see
            # sync_primary_flows).
            "route": self.default_number_route(self.line_devices(owner_user_id, number) or [extension]),
            "active": True,
        })
        self.ensure_extension_flow(owner_user_id, extension, voicemail=self.extension_voicemail_enabled(extension))
        # A customer past five devices gets the menu on the flows this made too,
        # exactly as if they had added the device from the console.
        auto_ivr = self.sync_auto_ivr(owner_user_id)

        self.add_activity(
            owner_user_id, actor_user_id or owner_user_id, "number.provisioned", "phone_number", number,
            f"Number {number} assigned with extension {extension}, SIP credentials and default call flows",
        )
        return {
            "number": number,
            "extension": extension,
            "display_name": display_name,
            "sip_username": next(
                (str(row["sip_username"]) for row in self.list_extensions(owner_user_id) if str(row["key"]) == extension),
                username,
            ),
            "sip_password": password,
            "device_linked": bool(device),
            "default_outbound": not has_default,
            "voicemail": self.extension_voicemail_enabled(extension),
            "flows": ["number", "extension"],
            "auto_ivr": auto_ivr,
        }
