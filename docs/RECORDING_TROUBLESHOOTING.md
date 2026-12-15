# Call recording: failures and recovery

This concerns **bridged call recordings**, not voicemail messages. Voicemail is
recorded by Asterisk's VoiceMail application in a separate persistent volume.

## Changes in this fix

- Mixing bridges request `proxy_media` so media stays inside Asterisk for the
  bridge recorder, instead of permitting native media optimizations.
- Legacy `slin16` settings are normalized to the Asterisk file-format name
  `sln16`. `slin16` is a codec name, not the recording file-format identifier.
- Recording/bridge notification failures cannot interrupt recording setup or
  downgrade a successful recording.
- A delayed failed-start response/failure event cannot overwrite an already
  finalized or deleted recording.
- The worker checks the most recent 200 ended failed recordings as well as
  unfinished recording states. Only positive stored-recording metadata from ARI
  promotes a failure to finalized; missing/unavailable ARI responses do not.
  It does not recreate missing audio or prove that a file contains audible speech.
- New failures carry a safe diagnostic (`recording_error`) without exposing raw
  upstream response bodies, passwords or filesystem paths in the console.
- Image builds assert the presence of required bridge/ARI recording modules.

## Rollout

Rebuild/redeploy **both** the API/ARI worker image and the Asterisk image from this
branch using your normal deployment procedure. Deploy during a maintenance window:
restarting Asterisk interrupts live calls. Update both HTTP and worker processes
so they share the additive `recording_error` schema change. Existing media volumes
must be preserved. **Do not run `docker compose down -v`.**

The changes apply to newly created bridges. The ARI worker's periodic reconciliation
can recover a false failure on an ended call if Asterisk still has its saved file.
A genuinely missing recording cannot be recovered by relabeling its database row.

## Diagnose an affected call

Replace `CALL_ID` below with the exact call ID from the recording card. These are
read-only checks; do not paste unfiltered logs containing customer phone numbers
or credentials into public issues.

```sh
docker compose logs --since=30m telephony-ari | grep -F 'CALL_ID'
docker compose logs --since=30m asterisk | grep -F 'CALL_ID'
docker compose exec asterisk asterisk -rx 'module show like recording'
docker compose exec asterisk asterisk -rx 'module show like format_wav'
docker compose exec asterisk asterisk -rx 'module show like bridge_softmix'
docker compose exec asterisk sh -c 'df -h /var/spool/asterisk/recording; df -i /var/spool/asterisk/recording; ls -ld /var/spool/asterisk/recording'
```

Check recorder write access **as the Asterisk runtime user**, not root:

```sh
docker compose exec --user asterisk:telephony asterisk sh -c \
  'test -w /var/spool/asterisk/recording && echo "recording directory writable"'
```

`test -w` is a basic permissions check, not proof that a filesystem can allocate
new data; inspect free space/inodes, mount health, and Asterisk's actual write error.

### Interpret the result

- **Storage/write error:** Inspect ownership, available space/inodes and read-only
  or remote-volume restrictions. The entrypoint normally gives the runtime user
  ownership of the recording volume. Do not fix this with world-writable modes.
- **Unsupported format:** Use `wav` for ordinary browser playback; verify the
  corresponding Asterisk format module is installed/loaded. Raw signed-linear
  and GSM formats are not reliably playable by browser audio controls.
- **No bridge audio:** Verify connected call legs, media/RTP reachability and
  the deployed proxy-media bridge configuration. A successful SIP call setup
  alone does not prove audio packets reached Asterisk.
- **401/403:** Verify private ARI credentials/permissions. Do not expose ARI
  publicly or paste its credentials into a ticket.
- **Conflict/409:** Inspect live/stored recording state before restarting a
  recorder. Do not overwrite or delete existing recordings to hide the error.
- **Timeout/network error:** The request may have succeeded at Asterisk even if
  the response was lost. Let reconciliation check for stored audio after the call
  ends; do not blindly start another recorder with the same name.

## Acceptance check

Enable recording globally and on the selected extension, use WAV, then place a
new call. Answer, speak from both ends, end the call, allow a worker reconciliation
cycle, and play/download the recording. Confirm audible content from both ends.
Check that disabled recording still creates no recorder and that recorder failure
does not drop the live conversation. Unit tests and image-module checks cannot
replace this deployment test.

## Download or delete recordings

The recording library and customer workspace provide **Download** for finalized
or available audio and a confirmed **Delete** action for ended recordings,
including failed entries. Download requests use an attachment response; inline
playback and byte-range support remain available.

Deletion removes stored audio through private ARI and marks the recording deleted
without removing the call history. A failed entry with no recording name can be
removed directly. An explicit ARI 404 is treated as already deleted; connectivity,
permission, and server errors leave the entry unchanged and return an error.
Live/finalizing recordings cannot be deleted. Session ownership and CSRF checks
apply. Background recovery cannot restore a deleted entry from a stale result.
Deleting is permanent: there is no undo and no recovery of removed audio.

## A new call has no recording entry

An ARI-originated channel may enter the application already in `Up` state. The
worker handles that StasisStart through the same answer path as ChannelStateChange;
it must not wait for an answer transition which occurred before Stasis ownership.
Duplicate answer reports must not create another bridge or recorder.

Recording remains opt-in at both platform and answering-extension levels. When
disabled, the worker logs `Recording skipped for call <id>` with both switch
values. The console recording page shows current scoped recording eligibility.
Switching it on later cannot create audio retroactively.

Direct physical-phone outbound/internal calls executed solely by the generated
Dial() dialplan do not traverse the ARI bridge recorder and are not captured in
this library. Distinguish these from provider inbound and console/API-initiated
calls before diagnosing missing audio. Recording direct dialplan calls requires
a separate call-lifecycle/recording integration; this answer-event correction
does not implement it. Live call IDs/logs are still required to identify the
cause of a particular deployed incident.

## Direct internal calls

Registered extension/browser endpoints now carry a server-set scoped source
identity and enter `Stasis(engineerip,internal,destination,source)` when dialing
a local extension. The worker validates both active extensions and matching
ownership, persists one internal call, rings the destination's endpoints, and
answers the caller only when a destination answers. Browser and physical phone
media profiles remain separate. The destination desk's ring/no-answer policy
and recording opt-in apply, together with the global recording switch.

Deploy the application image for both API and worker, and apply configuration
sync (PJSIP and dialplan reload) so existing endpoints receive the new source
variable. No Asterisk binary/image rebuild is needed. Calls from unbound legacy
SIP device accounts and phone-dialed external carrier calls still use the legacy
dialplan and are not integrated into this recorder. Earlier notes describing
all internal calls as untracked apply to versions before this integration.

## Direct external outbound calls

Bound registered SIP and browser extensions now enter the ARI service when
dialing external numbers, using a server-set extension identity. The worker
re-resolves the active assigned number and its provider rather than accepting
a trunk or caller ID supplied by the handset. The existing calling leg is
adopted without calling the employee again; it is answered after the remote
party answers. The normal bridge recorder and finalization apply.

Incoming provider calls, internal calls, console/API calls, and direct external
calls from bound extensions are supported. Global AND per-extension recording
opt-in still apply; this update does not enable recording without consent.
Unbound legacy device accounts still use the legacy dialplan and must be linked
to an extension for call tracking/recording. Earlier warnings about all direct
external calls being excluded describe older versions.

Deploy the updated application image to API and ARI worker and apply PJSIP and
dialplan configuration sync. No Asterisk image rebuild is required. Test a new
answered incoming and outgoing call and confirm audio playback after hangup.
Historical audio cannot be recreated.
