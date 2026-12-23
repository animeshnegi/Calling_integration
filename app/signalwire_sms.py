"""SignalWire SMS client (Compatibility API) and webhook signature checks.

Sending uses the Twilio-style LAML Messages endpoint - plain HTTP, no SDK:

    POST https://<space>.signalwire.com/api/laml/2010-04-01/Accounts/<PROJECT_ID>/Messages
    Authorization: Basic base64(<PROJECT_ID>:<API_TOKEN>)
    (form-encoded) From, To, Body, StatusCallback

Inbound messages and status callbacks are POSTed by SignalWire to the URLs
we configure; their HMAC-SHA1 signature (``X-SignalWire-Signature``) is
verified against the signing key from the SignalWire API credentials page,
using the same construction as Twilio's validateRequest.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re

import requests

E164_RE = re.compile(r"^\+[1-9]\d{7,14}$")
MAX_BODY_LENGTH = 1600


class SignalWireSMSError(RuntimeError):
    """SignalWire rejected the send, or could not be reached."""


def validate_number(value: str) -> str:
    number = str(value or "").strip()
    if not E164_RE.fullmatch(number):
        raise ValueError("Phone numbers must be in E.164 format, e.g. +15551234567")
    return number


def validate_body(value: str) -> str:
    body = str(value or "").strip()
    if not body:
        raise ValueError("Message body is required")
    if len(body) > MAX_BODY_LENGTH:
        raise ValueError(f"Message body must be at most {MAX_BODY_LENGTH} characters")
    if "\r" in body or "\n" in body:
        raise ValueError("Message body must be a single line")
    return body


def send_sms(*, space: str, project_id: str, api_token: str, to: str,
             from_number: str, body: str, status_callback: str | None = None) -> dict:
    """Send one SMS. Returns the parsed SignalWire response (status queued)."""
    if not space or not project_id or not api_token:
        raise SignalWireSMSError("SignalWire SMS is not configured")
    url = f"https://{space.rstrip('/')}/api/laml/2010-04-01/Accounts/{project_id}/Messages"
    data = {"From": from_number, "To": to, "Body": body}
    if status_callback:
        data["StatusCallback"] = status_callback
    try:
        response = requests.post(
            url, data=data, auth=(project_id, api_token), timeout=(5, 15),
        )
    except requests.RequestException as exc:
        raise SignalWireSMSError(f"SignalWire could not be reached: {exc.__class__.__name__}") from exc
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if not 200 <= response.status_code < 300:
        detail = str(payload.get("message") or payload.get("error") or "")[:200]
        raise SignalWireSMSError(
            f"SignalWire rejected the message (HTTP {response.status_code})"
            + (f": {detail}" if detail else "")
        )
    if not payload.get("sid"):
        raise SignalWireSMSError("SignalWire accepted the request without a message SID")
    return payload


def validate_signature(signing_key: str, signature: str, url: str, params: dict) -> bool:
    """Verify a SignalWire webhook signature (HMAC-SHA1, Twilio construction).

    The signed payload is the request URL followed by every POST parameter
    as ``key`` + ``value``, sorted by key. A missing key or signature never
    validates - inbound webhooks fail closed.
    """
    if not signing_key or not signature or not url:
        return False
    data = url
    for key in sorted(params):
        data += f"{key}{params[key]}"
    expected = base64.b64encode(
        hmac.new(signing_key.encode(), data.encode(), hashlib.sha1).digest()
    ).decode()
    return hmac.compare_digest(expected, str(signature))
