# Deployment

> Production requires `DATABASE_URI` pointing to a reachable MySQL database. The application creates missing tables automatically. Complete [MYSQL.md](MYSQL.md) before starting the containers. Guide

For building the images on a personal computer, exporting them, and importing them on a low-resource Google VM without rebuilding, follow [`OPERATIONS.md`](OPERATIONS.md) first. This guide covers telephony configuration and live verification.

## 1. Create/connect the private Docker network

If EngineerIP already creates a Docker network named `crm-network`, use it. Otherwise create it once:

```bash
docker network create crm-network
```

The telephony API joins that network, allowing the CRM container to reach it by its Docker DNS name.

## 2. Configure secrets and IPComms

```bash
cp .env.example .env
nano .env
```

Set strong random values for `SECRET_KEY`, `TELEPHONY_TOKEN`, `ASTERISK_ARI_PASSWORD`, `ASTERISK_AMI_PASSWORD`, and `ADMIN_PASSWORD`.

That is the whole file. Telephony itself is configured in the console, not in the
environment: sign in as the administrator, add the carrier under **Carrier
Providers**, then assign a number to a customer. The platform creates the extension,
its SIP credentials and the default call flows, so a new line works without a
redeploy.

`ASTERISK_EXTERNAL_ADDRESS` is only the first-boot fallback for the public SIP/RTP
address: once the admin panel's **Service address** is configured it becomes the
single source of truth, and the configuration sync restarts Asterisk by itself
when the rendered transports change - no manual restart needed. The Service
address must be a name or IP that resolves to **this server's own public IP**.
Call audio travels directly to whatever it resolves to, so a CDN or proxy DNS
record (for example a proxied/“orange-cloud” Cloudflare record) points RTP at a
machine that does not carry it and every call connects in silence; use a
DNS-only record or the bare IP. A name that does not resolve at all is refused
as a configuration error - the sync stops with a message naming the address,
and the last configuration that rendered keeps running until the record is
fixed.
`ASTERISK_RTP_START`/`ASTERISK_RTP_END` (default `10000-10100`) drive both
Asterisk's RTP range and Docker's published UDP ports, so they only need to match
the range opened in the firewall.

The seed values `ASTERISK_EXTENSIONS`, `DEFAULT_EXTENSION`, `EXTENSION_<number>_PASSWORD`
and the `IPCOMMS_*` block are optional and commented out in `.env.example`. They exist
only for deployments upgrading from a version that kept telephony settings in the
environment: set before first start, they pre-fill the database once, and the console
owns them afterwards. New installs can leave them out entirely.

**Never commit `.env` or provider credentials.**

## 3. RTP and firewall

The default RTP range is UDP `10000-10100`. Keep these aligned:

- `ASTERISK_RTP_START=10000`
- `ASTERISK_RTP_END=10100`
- Docker's published RTP range
- VPS firewall UDP `10000:10100`

The VPS firewall must be updated manually when the range changes.

## 3b. Local testing with any MySQL (no 1panel, no CRM network)

The database is never bundled in production compose: the app connects to
whatever `DATABASE_URI` in `.env` points at, so any MySQL works - a Docker
container, a host-installed server, or a managed cloud database.

The base `docker-compose.yml` attaches to two production-only external
networks (`crm-network` and the 1panel MySQL network), which do not exist on
a laptop or a plain test box. For local runs add the override file:

```bash
docker compose -f docker-compose.yml -f docker-compose.local.yml up --build
```

Pick the matching `DATABASE_URI` in `.env`:

- MySQL installed on the same machine:
  `mysql+pymysql://root:PASSWORD@host.docker.internal:3306/eip_telephony?charset=utf8mb4`
- Any other MySQL (remote server or managed database):
  `mysql+pymysql://USER:PASSWORD@203.0.113.5:3306/eip_telephony?charset=utf8mb4`
- No MySQL at all - start the bundled throwaway one (testing only):
  `docker compose -f docker-compose.yml -f docker-compose.local.yml --profile bundled-db up --build`
  with `DATABASE_URI=mysql+pymysql://eip:eip-local-password@mysql:3306/eip_telephony?charset=utf8mb4`

Production servers keep using `docker-compose.yml` alone, exactly as before.

## 4. Build/start

```bash
docker compose config
docker compose build
docker compose up -d
docker compose ps
docker compose logs --tail=200 asterisk
```

Static Asterisk configuration is part of the image. The dynamic PJSIP and dialplan files are stored in the shared `asterisk_dynamic_config` volume so the API/ARI worker can update Asterisk without rebuilding the image. `/etc/asterisk` itself is intentionally not a Docker volume, so a newly imported image cannot be masked by stale configuration.

The Asterisk entrypoint validates its runtime/ARI/AMI variables, creates required directories, and generates only the static PJSIP transports before starting Asterisk in the foreground. The ARI worker then bootstraps the administration database from optional environment credentials and renders extensions, providers, registrations, identify rules, and DID routing into the dynamic includes. Keeping SIP objects out of the static bootstrap file prevents duplicate PJSIP object errors after an admin reload. Docker's healthcheck verifies that Asterisk and `transport-udp` are ready before the worker synchronizes configuration.

## 5. Verify Asterisk

```bash
docker compose exec asterisk asterisk -rx 'core show version'
docker compose exec asterisk asterisk -rx 'pjsip show transports'
docker compose exec asterisk asterisk -rx 'pjsip show endpoints'
docker compose exec asterisk asterisk -rx 'pjsip show registrations'
docker compose exec asterisk asterisk -rx 'pjsip show contacts'
docker compose exec asterisk asterisk -rx 'http show status'
```

The first carrier milestone is:

```text
IPComms registration: Registered
```

If registration is rejected, check the SIP server, username, password, UDP 5060 access, source IP allow-list, and IPComms account status before testing a phone.

## 6. Test Zoiper through Asterisk

Do **not** put the IPComms trunk credentials into Zoiper. Register the phone to the
extension the console provisioned. Open the customer in `/admin`, or the customer
opens **Devices & SIP**, and use **Credentials** on the extension:

```text
Username: 101                     (the extension number - fixed by the platform)
Password: shown once by Credentials in the console
Server:   <VPS public IP or telephony hostname>
Port:     5060
Transport: UDP
```

Then verify:

```bash
docker compose exec asterisk asterisk -rx 'pjsip show contacts'
```

The extension should appear as reachable/available.

From Zoiper, dial a full E.164 number such as `+1...`. The dialplan sends the call through the configured provider endpoint.

## 7. Verify inbound DID

After carrier registration is confirmed, call the IPComms DID from an external phone.

Expected flow:

```text
PSTN -> IPComms -> Asterisk -> from-provider -> configured inbound extension -> Zoiper/IP phone
```

Watch the Asterisk console if troubleshooting:

```bash
docker compose logs -f asterisk
```

## 8. Verify Flask and ARI worker

```bash
docker compose logs --tail=100 telephony-ari telephony-api
curl http://127.0.0.1:5000/health
```

The API health endpoint should return HTTP 200 only when Asterisk is reachable and the ARI worker readiness file is fresh.

## 9. Connect EngineerIP CRM

Attach EngineerIP's CRM container to `crm-network` if it is not already attached:

```bash
docker network connect crm-network engineerip-crm
```

Then set the CRM integration base URL to:

```text
http://engineerip-telephony-api:5000
```

Use `POST /api/v1/calls` from server-side CRM code. Keep `TELEPHONY_TOKEN` server-side.

## 10. Outbound click-to-call verification

The intended production sequence is:

```text
CRM server
   -> POST /api/v1/calls
   -> persist call_id + employee channel ID
   -> Asterisk rings employee extension
   -> employee answers
   -> persist customer channel ID
   -> Asterisk originates customer through provider
   -> customer answers
   -> mixing bridge joins employee + customer
   -> optional bridge recording
   -> hangup
   -> recording finalized
   -> bridge destroyed
   -> call completed + CRM webhook
```

Test the complete sequence with a controlled destination and inspect both the API/ARI worker logs and Asterisk CLI output.

## 11. Restart/recovery verification

During an active test call:

```bash
docker compose restart telephony-ari
```

The worker reconciles persisted incomplete calls with channels that are still live in Asterisk. Verify that the call does not become orphaned and that the correct customer/bridge lifecycle continues.

## 12. WebRTC / TLS

Asterisk's HTTPS/WSS listener is on TCP 8089. The startup script creates a temporary self-signed certificate if none exists, which is useful for container bring-up but **is not a production browser certificate**.

Before browser WebRTC production use, mount a trusted certificate whose hostname matches the browser WSS hostname, or terminate TLS at the reverse proxy and configure the topology consistently.

Do **not** publish Asterisk ARI TCP 8088 to the Internet. ARI is reachable only from the private telephony Docker network.

## 13. VPS firewall

For the current IPComms UDP test, allow only what is required:

- UDP 5060 for SIP
- UDP 10000-10100 for RTP
- TCP 8089 only when using Asterisk WSS directly or as required by the reverse-proxy design
- TCP 5000 should normally remain private and not be publicly exposed

Do not open TCP 8088 for ARI or TCP 5038 for AMI to the Internet.

## 14. Split domains: web console vs. SIP phones

Web traffic and SIP traffic must travel different paths. The consoles, REST API
and webhooks are plain HTTPS and belong behind your reverse proxy. SIP
registration and call audio are UDP (5060 + the RTP range) — **a web proxy or
CDN cannot carry them**, which is why IP phones fail to register through a
proxied domain.

Use two DNS records:

| Domain | DNS | Carries |
| --- | --- | --- |
| `tel.example.com` | points at your reverse proxy | Admin/customer consoles, `/api/v1`, webhooks |
| `sip.example.com` | plain `A` record **directly to the server IP** (no proxy, no CDN, no Cloudflare orange cloud) | SIP 5060/udp, RTP 10000–10100/udp |

Then set both under **Settings → Server addresses** in the admin console
(`service_web_host` = `tel.example.com`, `service_host` = `sip.example.com`,
SIP port 5060). Every customer credential sheet, API example and webhook URL
follows automatically: phones are told to register at `sip.example.com:5060`,
and all API documentation is built on `https://tel.example.com`.

Example nginx server block for the web domain. It carries two proxied paths:
the consoles/API (`/`) and the softphone's WebSocket (`/ws`), forwarded to
Asterisk's HTTP/WebSocket server on loopback (the compose file publishes
`127.0.0.1:8088` for this; `127.0.0.1:8089` is the same listener over
Asterisk's own TLS):

```nginx
server {
    listen 443 ssl;
    server_name tel.example.com;
    # Allow the bounded ~2 MB multipart greeting upload. Ordinary API requests
    # retain the application's smaller limit; audio is validated separately.
    client_max_body_size 3m;
    # ssl_certificate ...; ssl_certificate_key ...;

    location / {
        proxy_pass http://127.0.0.1:5000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Real-IP $remote_addr;
    }

    include /etc/nginx/snippets/engineerip-softphone-websocket.conf;
}
```

The softphone dials `wss://<the host this page is served from>/ws` - the web
domain, not the SIP domain. That is deliberate: the SIP address must resolve
straight to this VM (or even be the bare IP) so call media can travel, and an
IP cannot hold a TLS certificate - while the web domain already has HTTPS with
a real one. The phone's settings offer the WebSocket address explicitly, so a
different topology (e.g. carrying `/ws` on a SIP-domain vhost instead) is one
field away.

SIP and RTP on `sip.example.com` are never proxied - the plain DNS record plus
open firewall ports 5060/udp and the RTP range are all a desk phone or a
desktop softphone needs.

### 1Panel / Docker nginx / OpenResty: install the active route

**Windows-built, image-only deployment?** Docker import does not copy scripts to
`/opt/Calling_integration`. Use the small tools archive or extract `/app/deploy-kit`
from a newly built/imported API image first; see
[`deploy/SOFTPHONE_TOOLS.md`](../deploy/SOFTPHONE_TOOLS.md). For the exact
image/file upload and verification sequence, use
[`deploy/RELEASE_CHECKLIST.md`](../deploy/RELEASE_CHECKLIST.md). After extracting the
archive, `python3 scripts/finish-deployment.py latest tel.engineerip.com`
performs the service start, host-tool refresh, route install and checks in one
command. The current repair needs no server-side build, Git pull, image
replacement or Asterisk restart.

The host-nginx example below does not apply unchanged to a **bridged proxy
container**. Its `127.0.0.1` is the proxy container itself. Pointing that upstream
at `127.0.0.1:8088` cannot reach a loopback-published Asterisk port on the Docker
host. A proxy in **host network mode** can use that loopback port.

From the updated repository **on the Docker VM**, first preview:

```bash
sudo python3 scripts/install-softphone-proxy.py --domain tel.engineerip.com
```

Then apply the reviewed plan:

```bash
sudo python3 scripts/install-softphone-proxy.py --domain tel.engineerip.com \
  --apply --connect-network
```

Use your web hostname. If multiple nginx/OpenResty containers are running, add
`--proxy-container NAME` (find the intended proxy in `docker ps`). This is for
nginx/OpenResty in Docker, not an external managed gateway or nginx on another VM.

The installer:

1. Finds the proxy binary/startup config and exact active HTTPS `server_name`
   through `nginx -T`. It never prints that raw dump or Docker environments.
2. Resolves the vhost to its **persistent mounted file on the VM**, refusing an
   unmounted/read-only/ambiguous vhost or an unmanaged exact `/ws` location.
3. Requires a real SIP WebSocket upgrade **directly from Asterisk** before any
   modification. If Asterisk fails, it stops without changing files/networks.
4. Uses host loopback for host networking. With bridging it uses Docker DNS
   `engineerip-asterisk:8088`, reuses a shared network or, only with explicit
   `--connect-network`, attaches the proxy to the existing private network.
   No additional HTTP/ARI port is published to the Internet.
5. Adds only the exact `/ws` location in that HTTPS vhost. It leaves certificates,
   other sites and the existing Flask/API route intact. Before edits it saves a
   private `*.engineerip-*.bak` backup. It preserves file-bind-mount inodes.
6. Runs `nginx -t` and reloads **only the proxy**. Rejection restores the original
   file and rolls back a newly added network attachment. It never restarts
   Asterisk, changes SIP credentials or places calls.
7. Checks `wss://HOST/ws` with trusted TLS and the real SIP subprotocol. It reports
   **PASS only for a valid HTTP 101 handshake**. If the installed route is valid
   but the public path still fails (e.g. an outer CDN/proxy), it keeps the valid
   route/backup, reports `NOT VERIFIED`, and exits nonzero rather than claiming
   the problem fixed.

**Persist Docker networking in 1Panel.** A live `docker network connect` survives
container restarts, not replacement/recreation. For a bridged proxy, add the shared
network as an **external network in its 1Panel-managed Compose configuration**, and
keep its existing network attachments. Adapt the actual service name; for example:

```yaml
services:
  openresty:  # use the existing proxy service name
    networks:
      # Keep this service's existing networks as well.
      - engineerip-telephony-internal
networks:
  engineerip-telephony-internal:
    external: true
    name: engineerip-telephony-internal
```

Do not add `networks` to a service that already uses `network_mode: host`; it does
not need the additional network. The installer does not rewrite a panel's Compose
file or remove existing networks. 1Panel may regenerate site configuration after
panel edits: re-run the dry-run/check after such edits. Running the installer
again is idempotent for its own route.

The installer requires root, Python 3 and access to the local Docker daemon, but no
SIP/provider password. Review and apply it on the VM; committing it to Git alone
cannot alter the live proxy.

### Apply and verify the softphone route (host nginx)

The application does **not** serve `/ws`; Asterisk does. Rebuilding or importing
the API image cannot add a route to an existing host nginx configuration. The
ready-to-use snippet is `deploy/nginx/softphone-websocket.conf`. It exposes only
`location = /ws`, preserves the Upgrade headers and SIP subprotocol, and uses
`proxy_pass http://127.0.0.1:8088;` without rewriting the URI. It does not expose ARI.

On the VM, from this repository:

```bash
sudo install -d -m 0755 /etc/nginx/snippets
sudo install -m 0644 deploy/nginx/softphone-websocket.conf \
  /etc/nginx/snippets/engineerip-softphone-websocket.conf
sudo nginx -T 2>&1 | less
```

Find the **active HTTPS `server {}`** for your web domain, e.g.
`server_name tel.engineerip.com;`. Back up its file, then include the snippet
**inside that server block**, alongside `location /`, as shown above. Replace an
existing `/ws` stanza rather than including it twice. Do not create a second
`server_name` block or put the include at global/http scope. Copying the snippet
without this include does not enable the route.

```bash
sudo nginx -t && sudo systemctl reload nginx
# No Asterisk restart is needed to add/reload this nginx route.
docker port engineerip-asterisk 8088
# Expected: 127.0.0.1:8088 (never 0.0.0.0).
python3 scripts/check-softphone-websocket.py ws://127.0.0.1:8088/ws \
  --origin https://tel.engineerip.com
python3 scripts/check-softphone-websocket.py wss://tel.engineerip.com/ws
```

Use your own web hostname in place of `tel.engineerip.com`. The checker uses
Python's standard library, verifies public TLS, sends `Sec-WebSocket-Protocol:
sip`, validates the HTTP 101/accept/selected subprotocol, and exits nonzero on
failure. It does not send SIP credentials, register a phone or place a call. A
plain GET/HEAD is **not** a valid handshake test. Passing proves the transport
upgrade only; registration and media still need their own checks.

- **Direct check passes, public check returns 404:** inspect the active HTTPS
  vhost, route precedence, and any upstream proxy/CDN. The public path is not
  reaching a working Asterisk handler. Nginx may be forwarding it to Flask.
- **Direct check also returns 404:** inspect Asterisk before changing nginx:
  `docker exec engineerip-asterisk asterisk -rx "http show status"`,
  `module show like res_http_websocket`, and
  `module show like res_pjsip_transport_websocket`. The `/ws` URI and both modules
  must be available. An HTTP 404 alone cannot prove which hop generated it.
- **Direct connection refused:** check the running container/listener and its
  loopback port mapping. If an older container needs recreation to apply changed
  mappings, schedule it separately; recreating Asterisk can interrupt active calls.
- **Public 502/503/504:** inspect nginx's error log and upstream connectivity.
  If nginx itself runs in Docker, `127.0.0.1` is the nginx container, **not** the
  host. Adapt the snippet's upstream to `asterisk:8088` on a shared private network;
  do not expose the whole Asterisk HTTP server to the Internet.
- **400/426:** with the checker (which sends proper Upgrade headers), inspect
  header forwarding and the SIP subprotocol. With a plain HTTP probe these
  responses may simply mean a handler requires a WebSocket upgrade.


## 15. Production hardening

- Use strong unique SIP credentials per employee.
- Disable anonymous SIP.
- Restrict inbound provider identification to IPComms source addresses.
- Apply outbound destination permissions and call-duration limits.
- Use TLS/SRTP for browser/device traffic where appropriate.
- Back up Asterisk configuration and call/recording storage.
- Monitor disk usage if recordings are enabled.
- Rate-limit public API endpoints at the reverse proxy.
- Keep `.env` and certificates outside Git.
- Run dependency/container vulnerability scans before production release.
- Test outbound-call authorization and rate limits against the real CRM identity model before enabling click-to-call for multiple users.

## Testing boundary

Automated tests verify the Python application and call-state transitions with fake Asterisk clients. They cannot prove live carrier registration, inbound DID delivery, NAT/audio, Zoiper registration, WebRTC microphone access, RTP quality or IPComms behavior. Those require the deployed VPS and live provider account.

## Shared rate limits and trusted proxies

API and login limits are now atomic database-backed fixed-window counters shared
by Gunicorn workers and replicas using the same database. Authenticated requests
are limited by API identity; outbound calls share an account budget across that
account's keys. Failed authentication is limited by client IP; login also limits
the username. Counters expire automatically (stale keys are removed after one
day). Fixed windows can permit a burst on either side of a boundary; enforce
stricter traffic/connection budgets at the edge for public deployments.

`TRUSTED_PROXY_HOPS` defaults to `0`: forwarding headers are not trusted. Only
set it (usually to `1`) when the API can be reached **exclusively** through that
many trusted proxies, and every proxy overwrites or sanitizes forwarding headers.
Do not enable it on a publicly reachable API port. With one trusted nginx proxy,
include:

```nginx
proxy_set_header X-Forwarded-For $remote_addr;
proxy_set_header X-Forwarded-Proto $scheme;
```

`X-Real-IP` alone does not configure Werkzeug's client address. Verify observed
addresses using two different clients before enabling public signup/login.
Database outages fail closed rather than silently falling back to per-process
counters; monitor database availability and rate-limit responses.

## Webhook egress policy

Customer-created and environment/bootstrap webhook URLs must target the public
internet. Private, loopback, link-local, reserved and mixed public/private DNS
answers are rejected at delivery time; IP literals are also checked at save time.
Redirects and environment HTTP proxies are disabled. Each delivery resolves DNS
again and pins the connection to a validated IP, retaining hostname certificate
verification and TLS SNI. Private webhook destinations are **not supported**.

Back this application policy with an egress firewall/network policy denying
webhook access to internal control planes and cloud metadata. Permit only the
public webhook ports required by your integrations. Existing private endpoints
will fail after this upgrade; migrate them to a public authenticated receiver.

## Call ownership upgrade

New calls snapshot `owner_user_id` before origination. Extension deletion,
renumbering or reassignment does not transfer historical call access. On the
first upgraded startup, legacy NULL ownership is frozen from the current scoped
extension identity. Bare-digit identities are attributed only if globally
unambiguous; ambiguous, orphaned and platform records use internal owner `-1`
and are visible to platform administrators only. This one-time inference cannot
reconstruct historical reassignment: take a backup and audit historical ownership
before upgrading. Never assign ambiguous records merely by matching digits;
reconcile them from authoritative historical evidence. Check affected records via
an administrator's call history or `SELECT call_id,extension FROM calls WHERE
owner_user_id=-1` using a restricted operations session.

## Idempotency recovery and retention

Call reservations are durable in `call_requests`, including the request hash and
a deterministic call ID. An unfulfilled reservation has a 60-second lease; a
retry after expiry uses the **same** primary key, so a late original request
cannot insert another call and originate twice. A persisted call is returned on
replay even if the HTTP process died before sending its response. A persisted
call is not automatically re-originated: inspect its status and reconcile with
ARI before a deliberate new call. Worker restart recovery handles calls whose
channels no longer exist.

Keys are not automatically reused after 24 hours. Retain reservation rows for as
long as clients may retry. Do not delete them independently of call retention:
doing so loses the stored request fingerprint. To place a new call, use a new
key. Monitor growth and archive reservations together with their call history
under an explicit retention/replay policy.

During upgrade, completed reservations in the old `api_idempotency` table are
honored for their original 24-hour lifetime. Their original payload hash is
unknown; the first upgraded replay pins the hash to the supplied payload. Legacy
in-flight rows have no recoverable call ID and return 409 until reconciled or the
legacy 24-hour window expires. Do not blindly delete such rows and retry; first
check call/ARI records to rule out an already originated call.

### Personal greeting upload returns HTTP 413

Deploy the application version with the endpoint-specific greeting upload limit.
Normal requests retain a 64 KiB limit, while an authenticated greeting upload
allows 2,100,000 bytes including multipart overhead. A 120-second, mono 8 kHz
16-bit PCM WAV is 1,920,044 bytes; conversion happens in the browser.

The external nginx/OpenResty proxy must also allow this request. In the HTTPS
server block for the telephony web domain, set `client_max_body_size 3m;`, test
configuration with `nginx -t`, then reload that proxy. If a more-specific location
sets a lower limit, update it too. For a Docker proxy, execute the test/reload
inside its actual container. Do not run blind host commands if the proxy lives
in Docker, and do not globally raise Flask's API limit to accommodate uploads.
