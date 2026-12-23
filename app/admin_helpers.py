"""Pure helpers shared by the settings store and the admin routes.

Extension identity helpers (digits / number scope / PJSIP endpoint names /
voicemail mailboxes), registration lookups and the shared database-error
constants. Nothing here touches the database or Flask state.
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

from pymysql.err import IntegrityError as MySQLIntegrityError

DB_INTEGRITY_ERRORS = (sqlite3.IntegrityError, MySQLIntegrityError)
INPUT_DB_ERRORS = (ValueError, TypeError, sqlite3.IntegrityError, MySQLIntegrityError)


def extension_digits(value: Any) -> str:
    """The three digits a person dials: the part before `@` in an extension key."""
    return str(value or "").strip().split("@", 1)[0]


def extension_scope(value: Any) -> str:
    """The number an extension belongs to: the part after `@`, "" when it has none.

    Extensions are numbered per phone number - every number starts at 101 - so
    the three digits alone are not an identity any more. The stored key carries
    both: `101@+13025550001` is extension 101 on that line, and a bare `101` is a
    row with no number of its own - the platform's own devices, and rows written
    before numbers had their own extension sets.
    """
    text = str(value or "").strip()
    return text.split("@", 1)[1] if "@" in text else ""


def extension_key(digits: Any, scope: Any = "") -> str:
    """Build the identity string for an extension: digits, and the number it is on."""
    digits = extension_digits(digits)
    scope = str(scope or "").strip()
    return f"{digits}@{scope}" if scope else digits


def endpoint_name(value: Any) -> str:
    """The globally unique PJSIP identity of one extension.

    Digits plus the line they belong to - `101-13025550001` - so two 101s can
    never collide, `PJSIP/101` is never ambiguous, and the name carries no `@`
    (a PJSIP section would parse that as a key/value pair). A platform row keeps
    its digits: it answers only in the operator's own context.
    """
    digits = extension_digits(value)
    scope = extension_scope(value)
    if not digits:
        return str(value or "")
    if not scope:
        return digits
    return f"{digits}-{re.sub(r'[^0-9]', '', scope)}"


def browser_username(username: Any) -> str:
    """The SIP identity the browser softphone signs in with.

    A phone's identity is shared by every kind of device only in appearance:
    Asterisk matches an inbound request to the endpoint named after the From
    user, so a Zoiper signing in as `AUMPNO_101` would be answered by the
    WebRTC endpoint that name once pointed at - and every call to it carried
    DTLS-SRTP the softphone cannot speak. The browser therefore gets its own
    identity, `AUMPNO_101-webrtc`, on its own endpoint, AOR and auth, and the
    plain username belongs to plain SIP alone. The password is the same, so a
    person only ever knows one secret.
    """
    text = str(username or "").strip()
    return f"{text}-webrtc" if text else ""


def parse_ice_servers(value: Any) -> list[dict[str, Any]]:
    """The browser's ICE servers: STUN, plus TURN where the network needs it.

    A softphone behind a router only offers its private address unless a STUN
    server lets it discover the public one - Asterisk then has nothing to send
    audio to and the call rings in silence. The shape is the browser's own
    RTCIceServer list, handed to the softphone with its sign-in:
    `[{"urls": "stun:host"}, {"urls": ["turn:host"], "username": "u", "credential": "p"}]`.
    """
    text = str(value or "").strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except ValueError as exc:
        raise ValueError(
            'ICE servers must be JSON, e.g. [{"urls": "stun:stun.example.com"}]'
        ) from exc
    if not isinstance(parsed, list):
        raise ValueError("ICE servers must be a JSON list of {urls, username?, credential?} objects")
    servers: list[dict[str, Any]] = []
    for entry in parsed:
        if not isinstance(entry, dict):
            raise ValueError("Each ICE server must be an object with a urls field")
        urls = entry.get("urls")
        urls = [urls] if isinstance(urls, str) else urls
        schemes = {"stun", "stuns", "turn", "turns"}
        if (
            not isinstance(urls, list) or not urls
            or not all(isinstance(item, str) and item.split(":", 1)[0] in schemes for item in urls)
        ):
            raise ValueError("Each ICE server needs urls like stun:host or turn:host (or a list of them)")
        clean: dict[str, Any] = {"urls": urls[0] if len(urls) == 1 else urls}
        for field in ("username", "credential"):
            if entry.get(field) is not None:
                if not isinstance(entry[field], str):
                    raise ValueError(f"ICE server {field} must be text")
                clean[field] = entry[field]
        servers.append(clean)
    return servers


def extension_mailbox(key: Any) -> str:
    """The voicemail mailbox of an extension: unique, readable, filename-safe.

    A mailbox has to be unique inside the voicemail context, and extension
    numbers repeat across a customer's lines, so a scoped extension is
    `101-13025550001` while a row with no number of its own keeps the plain `101`
    its messages have always been filed under.
    """
    digits, scope = extension_digits(key), extension_scope(key)
    return f"{digits}-{re.sub(r'[^0-9]', '', scope)}" if scope else digits


def device_registration(account: dict, live: dict[str, str]) -> str:
    """Is this device account signed in?

    A phone registers under one of three names, depending on how it was set up:
    the extension it answers, the SIP username it authenticates as, or the
    generated device identity.
    """
    username = str(account.get("sip_username") or "")
    safe_username = re.sub(r"[^A-Za-z0-9_-]", "-", username).strip("-")[:64]
    key = str(account.get("extension") or "")
    endpoint = ""
    if extension_digits(key):
        # A device keyed to an extension is dialled - and so reported - under that
        # extension's endpoint name, the identity that carries the line.
        endpoint = endpoint_name(extension_key(
            extension_digits(key), extension_scope(key) or str(account.get("phone_number") or ""),
        ))
    for resource in (key, endpoint, username, f"device-{safe_username}"):
        if resource and resource in live:
            return "online" if live[resource] in {"online", "available"} else "offline"
    return str(account.get("registration_status") or "offline")


def device_account_for_extension(row: dict, accounts: list[dict]) -> dict | None:
    """The live device account that signs in as one extension, if there is one.

    A device is keyed to one extension of one line: it names that extension's key
    (`101@+13025550001`), or the digits while its own `phone_number` pins down
    the line. Nothing else counts, so the reception phone of one line never
    reports or rotates the secret of the other line's 101.
    """
    key = str(row.get("key") or extension_key(row.get("digits"), row.get("number") or ""))
    digits = str(row.get("digits") or extension_digits(key))
    number = str(row.get("number") or "")
    matches = []
    for account in accounts:
        if not account.get("active"):
            continue
        link = str(account.get("extension") or "").strip()
        if not link or extension_digits(link) != digits:
            continue
        if extension_scope(link):
            if link == key:
                matches.append(account)
            continue
        pinned = str(account.get("phone_number") or "")
        if not pinned or pinned == number:
            matches.append(account)
    return matches[0] if len(matches) == 1 else None


def extension_registration(extension: dict, live: dict[str, str], accounts: list[dict]) -> str:
    """Is any phone signed in as this extension, or as a device that answers it?

    Every name that answers for one extension is checked: the identity it logs in
    with, the unique endpoint name it is dialled on, and each device account
    keyed to this very line and extension - so two 101s are told apart by the
    number, never by the digits alone.
    """
    digits = str(extension.get("digits") or extension_digits(extension.get("extension")))
    number = str(extension.get("number") or extension_scope(extension.get("key") or extension.get("extension")))
    endpoint = str(extension.get("endpoint") or "")
    if not endpoint and digits:
        # A row built by hand (a test, an older caller) still names the endpoint
        # the renderer would give it: digits plus the line, or the digits alone
        # for a platform row.
        endpoint = endpoint_name(extension_key(digits, number))
    names = [str(extension.get("sip_username") or ""), endpoint]
    for account in accounts:
        if extension_digits(account.get("extension") or "") != digits:
            continue
        # A device answers this extension when it is keyed to this very line: the
        # account names either the key or the number, and both say the same.
        account_number = str(account.get("phone_number") or "") or extension_scope(account.get("extension") or "")
        if number and account_number and account_number != number:
            continue
        names.append(str(account.get("sip_username") or ""))
    # Every name that answers for this extension shares one set of contacts, so
    # any of them being online is this extension being signed in.
    states = [live[name] for name in names if name and name in live]
    if any(state in {"online", "available"} for state in states):
        return "online"
    if states:
        return "offline"
    # Asterisk answered and none of this extension's endpoints is signed in:
    # that is a phone that is not registered, which is the usual reason a call
    # does not ring. Asterisk not answering at all is a different case, and the
    # callers of this function leave the field out entirely for it.
    return "offline"


def same_account(left: Any, right: Any) -> bool:
    """Do these two owner_user_id values name the same account?

    A blank value is the platform's own resources, so "no owner" and "the
    platform" are the same thing - and extension numbers, devices and dial plans
    all have to agree on that.
    """
    def normalise(value: Any) -> str:
        return "" if value is None else str(value).strip()

    return normalise(left) == normalise(right)
