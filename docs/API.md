# EIP Telephony Control API

The Flask telephony service is reachable from EngineerIP over the private Docker network. Port `5000` is not published publicly.

## Authentication

All `/api/v1/*` endpoints require:

```http
Authorization: Bearer <TELEPHONY_TOKEN>
```

Production retains `TELEPHONY_TOKEN` as an emergency/legacy master credential. Normal CRM integrations should create a separate `eip_...` key in **Admin > API keys** with least-privilege scopes. API keys are generated with cryptographic randomness, displayed once, stored only as SHA-256 hashes, track last use, and can be revoked. Invalid credentials return 401 and insufficient scopes return 403. Never put any API key, master token, ARI password, SIP password, or provider credential in browser JavaScript.

Available scopes are `calls:read`, `calls:write`, `config:read`, `recordings:read`, `voicemail:read`, `voicemail:write`, and `webhooks:manage`; `*` is full access.

The API uses shared database-backed fixed-window limits: 120 requests/minute per authenticated API identity and 30 outbound calls/minute per customer account (across its keys). Unauthenticated failures are limited by client IP. Login has separate IP/username limits. Add edge traffic limits and configure trusted proxies as described in [deployment](DEPLOYMENT.md#shared-rate-limits-and-trusted-proxies).

## Health

```http
GET /health
```

No authentication is required. It returns whether Asterisk and the dedicated ARI event worker are ready.

## Extensions

```http
GET /api/v1/extensions
Authorization: Bearer <TELEPHONY_TOKEN>
```

Returns the configured active extension numbers and the default extension. SIP
passwords are never returned. `extensions` is the digits a person dials (the same
digits may appear twice when two of the account's lines each hold them), and `keys`
names one device each (`101@+13025550001`) - which is what a caller sends to reach a
particular line's 101, and what the call records carry.

## Phone numbers and ownership

```http
GET /api/v1/numbers
GET /api/v1/numbers?extension=101
Authorization: Bearer <TELEPHONY_TOKEN>
```

Returns configured DIDs with provider, owning `inbound_extension`, active state and
`default_outbound`. Use this before presenting caller-ID choices in a CRM. It never
returns provider credentials. `inbound_extension` is the extension key
(`101@+13025550001`), which is what tells the same digits on two of a customer's
numbers apart; `?extension=101` narrows the list to the numbers whose own extension
set carries those digits (two such numbers are both listed - a filter, not a guess),
while a key or a mailbox name (`101-13025550001`) narrows to that one line.

## Start outbound call

```http
POST /api/v1/calls
Content-Type: application/json
Authorization: Bearer <CRM_API_KEY>
Idempotency-Key: <unique CRM request UUID>

{
  "contact_id": "582",
  "member_id": "37",
  "extension": "102",
  "phone": "+16235551234",
  "caller_id_number": "+13025550102"
}
```

`phone` must be E.164 format. `extension` is the extension the call is placed as - the
three digits the person dials (`102`) while they name one extension of the account, or
the key (`102@+13025550001`) when two of its numbers both hold them; a bare `102` with
several matches is refused with an explicit ambiguity error rather than guessed. If
omitted, the account's default extension is used. `caller_id_number` is optional, but
when supplied it must be an active number of the same account; otherwise the
extension's own line is presented - **caller ID comes from the phone number the
extension belongs to**, never from the digits and never from the account, so two 101s
on two lines present their own number. An extension that has no line of its own
presents nothing, and the call is rejected with *"No active callback number is
assigned to this extension"*. See [`NUMBER_OWNERSHIP.md`](NUMBER_OWNERSHIP.md).

Send a unique `Idempotency-Key` (8–128 safe characters) for every user click/CRM job. The key is scoped to the API client and retained durably; never reuse a key for a different call payload. Reuse with different input returns 409. An unfulfilled reservation can be retried after its 60-second lease; retries retain the same call ID. A successful replay returns HTTP 200 with the original call and `idempotent_replay: true`; a concurrent in-progress duplicate returns 409. This prevents network retries from originating duplicate paid calls. A persisted call is returned even if the original HTTP process crashed; it is not re-originated. See the [recovery and upgrade policy](DEPLOYMENT.md#idempotency-recovery-and-retention).

The production call lifecycle is employee-first:

1. Persist the call and deterministic employee channel ID.
2. Originate the employee extension into the ARI application.
3. Wait for the employee channel to reach `Up`.
4. Persist the deterministic customer channel ID before originating the customer leg.
5. Originate the customer through the selected SIP provider.
6. Wait for the customer channel to reach `Up`.
7. Create a deterministic mixing bridge and add both channels.
8. Mark the call answered and persist `answered_at`.
9. Start bridge recording when enabled for the system and extension.
10. On channel destruction, hang up the other leg, stop recording, destroy the bridge, persist final duration/status and emit the completion webhook.

The ARI worker also reconciles persisted incomplete calls with live Asterisk channels after a worker restart.

## Browser call launcher

`POST /api/v1/browser/call` is **disabled by default**. Enable it only after implementing short-lived, narrowly scoped browser credentials. The master `TELEPHONY_TOKEN` must not be exposed to browser JavaScript.

## Get / hang up / disposition

```http
GET  /api/v1/calls/<call_id>
POST /api/v1/calls/<call_id>/hangup
POST /api/v1/calls/<call_id>/disposition
```

All require the Bearer token. Call IDs are syntactically validated before lookup. Disposition and notes have length limits.

## Asterisk event intake

```http
POST /api/v1/webhooks/ari
Authorization: Bearer <TELEPHONY_TOKEN>
Content-Type: application/json
```

This endpoint is disabled by default (`ENABLE_ARI_WEBHOOK=false`) and requires full access when deliberately enabled for isolated testing. Keep it disabled in production. The private ARI WebSocket worker is the normal event consumer.

## Security limits

- Maximum request body: 64 KiB.
- General authenticated API rate limit: 120 requests/minute per client address.
- Outbound call creation limit: 30 requests/minute per client address.
- Phone numbers are restricted to E.164 syntax before reaching Asterisk.
- Exceptions from Asterisk are logged server-side and are not returned to clients.
- Security response headers are added to Flask responses.
- Diagnostic UI is disabled by default.
- Browser call API is disabled by default.
- Asterisk ARI TCP 8088 stays on the private Docker network and host loopback; only the exact `/ws` SIP transport is proxied publicly.
- Asterisk TLS port 8089 is published on host loopback only. Public browser TLS normally terminates at nginx and `/ws` forwards to loopback HTTP 8088.

## Errors

Typical responses:

- `400` — invalid JSON, phone, extension, or disposition data.
- `401` — missing, invalid, expired/revoked Bearer credential.
- `403` — authenticated API key lacks the endpoint scope.
- `404` — call not found or disabled endpoint.
- `429` — API or outbound-call rate limit exceeded.
- `502` — Asterisk unavailable while starting a call.
- `503` — Asterisk/ARI worker unavailable for `/health` or outbound calls.

## CRM webhook events

When `CRM_WEBHOOK_URL` is configured in production, `CRM_WEBHOOK_TOKEN` is required and is sent as a Bearer token to the CRM.

The service emits lifecycle events including:

```text
call.started
call.employee_ringing
call.employee_answered
call.customer_dialing
call.bridged
call.answered
call.recording_started
call.recording_finished
call.recording_failed
call.recording_announcement_failed
call.recording_deleted
call.ringing
call.ivr_extension_selected
call.ivr_fallback
call.voicemail
call.missed
call.completed
call.failed
call.disposition
```

The complete list, with meanings, is in [`WEBHOOKS.md`](WEBHOOKS.md). The browser documentation page at `/documentation` describes the same events and is checked against the server by `tests/test_api_docs.py`.

CRM handlers should treat `call_id` as the stable identifier and make webhook processing idempotent.

## SMS

SignalWire SMS is platform-level: an administrator configures one Space,
Project ID, API token and signing key (console → **SMS**, stored encrypted).
Customer API keys use the `sms:read` / `sms:write` scopes. Sending is only
allowed from an active number the caller owns, and a recipient who has texted
`STOP` to one of your numbers is refused. US 10DLC numbers need Campaign
Registry brand/campaign registration before SignalWire will send.

Send a text:

```bash
curl -X POST https://your-host/api/v1/sms/send \
  -H "Authorization: Bearer <API_KEY>" -H 'Content-Type: application/json' \
  -d '{"to": "+15551234567", "from": "+13025550123", "body": "Your appointment is tomorrow."}'
```

Returns `201` with the SignalWire `sid` and `queued` status. Final delivery
state arrives asynchronously via SignalWire status callbacks and is shown in
message history.

List message history:

```bash
curl https://your-host/api/v1/sms/messages?limit=50 \
  -H "Authorization: Bearer <API_KEY>"
```

Inbound texts are recorded and forwarded to the owning customer's signed CRM
webhooks as `sms.received`:

```json
{"event": "sms.received", "from": "+15551234567", "to": "+13025550123",
 "body": "Hello", "message_sid": "SM..."}
```

To receive texts, point each number's SignalWire application webhook at
`POST /api/v1/webhooks/signalwire/sms` and the per-send status callback at
`POST /api/v1/webhooks/signalwire/sms-status`. Both verify the
`X-SignalWire-Signature` HMAC.

## Recordings

List calls that have recording metadata:

```http
GET /api/v1/recordings
Authorization: Bearer <TELEPHONY_TOKEN>
```

Stream a finalized recording by its **call ID**:

```http
GET /api/v1/recordings/<call_id>/file
Authorization: Bearer <TELEPHONY_TOKEN>
Range: bytes=0-
```

The response uses `Content-Disposition: inline`. HTTP range requests are passed to private ARI so compatible clients can seek. A recording is available only after its status is `finalized`; deleted, failed, active, or unknown recordings return 404. Do not put the master bearer token in a public HTML audio element. CRM should authorize its user server-side and proxy this endpoint when browser playback is required.

Example download:

```bash
curl --fail --location \
  -H "Authorization: Bearer $TELEPHONY_TOKEN" \
  -o call.wav \
  "http://telephony-api:5000/api/v1/recordings/$CALL_ID/file"
```

## Webhook management

Webhook responses never return the stored bearer token; `has_token` indicates whether one exists.

```http
GET /api/v1/webhooks
Authorization: Bearer <TELEPHONY_TOKEN>
```

Create a webhook:

```http
POST /api/v1/webhooks
Authorization: Bearer <TELEPHONY_TOKEN>
Content-Type: application/json

{
  "name": "Production CRM",
  "url": "https://crm.example.com/api/telephony/events",
  "token": "a-long-random-shared-secret",
  "events": "call.started,call.answered,call.completed,call.failed",
  "active": true
}
```

Use `"events": "*"` for all call events. To update, send the returned `webhook_id` as `id`. Leave `token` empty during an update to retain the existing encrypted token.

Test delivery:

```http
POST /api/v1/webhooks/<webhook_id>/test
Authorization: Bearer <TELEPHONY_TOKEN>
```

The receiver gets:

```json
{
  "event": "webhook.test",
  "sent_at": "2026-09-18T12:00:00+00:00",
  "source": "engineerip-telephony"
}
```

Delete:

```http
DELETE /api/v1/webhooks/<webhook_id>
Authorization: Bearer <TELEPHONY_TOKEN>
```

Webhook configuration can also be managed in `/admin`. Database webhook tokens are encrypted using a key derived from `SECRET_KEY`. When one or more database webhooks exist they replace the legacy single `CRM_WEBHOOK_URL`; the environment URL remains a bootstrap fallback only while the database list is empty.

## Voicemail API

Extension mailbox messages can be listed, played, marked read, and deleted through bearer-authenticated endpoints:

```text
GET    /api/v1/voicemail/mailboxes
GET    /api/v1/voicemails?extension=101&folder=inbox               (while one extension of the key holds the digits)
GET    /api/v1/voicemails?extension=101-13025550001&folder=inbox    (the mailbox of 101 on +13025550001)
GET    /api/v1/voicemails?extension=101@+13025550001&folder=inbox   (the same box, named by its key)
GET    /api/v1/voicemails/101-13025550001/inbox/msg0000/file
POST   /api/v1/voicemails/101-13025550001/inbox/msg0000/read
DELETE /api/v1/voicemails/101-13025550001/old/msg0000
```

Voicemail is number-scoped, so **a three-digit extension is resolved only within the
current phone number**: two of the token's lines that both hold 101 are two mailboxes
(`101-13025550001` and `101-13025550002`, each listed by `/api/v1/voicemail/mailboxes`
with its own `key`, `number` and `mailbox`), and a request that says only `101` while
two hold it is refused with an explicit ambiguity error - never guessed. The mailbox
name and the key are both accepted, so a CRM written against either keeps working.

Valid folders are `inbox`, `old`, and `urgent`. Audio supports HTTP conditional/range delivery. Mailbox PINs are write-only admin values and are never included in responses. See [`VOICEMAIL.md`](VOICEMAIL.md) for call flow, response fields, storage, phone access, security, and troubleshooting.

## Customer-owned API keys

Keys created by a customer account carry that account's immutable owner ID. Every resource response and action is constrained to it: extensions, numbers, calls, recordings, voicemail, and webhooks. Customer keys never return upstream SIP provider configuration. A platform key has system-wide scope. The authorization boundary is enforced by the API even if a customer supplies another account's extension, call ID, recording ID, mailbox, webhook ID, or number.
