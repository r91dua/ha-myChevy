# Decisions behind vehicle updates

This experimental integration has been tried on one 2025 Chevrolet Equinox EV. A successful EV refresh produced a silent push with telemetry. A door lock produced a silent `SUBS_NOTFN` with a GM command history URL and a success status. Other subscription actions and request matching have only been tested with fixtures. Unsolicited alerts, delivery alongside a phone and behavior on other vehicles remain unverified. The disconnected status payload formats are covered by simulated responses. See the [architecture](ARCHITECTURE.md) for implementation paths.

## Separate a command outcome from a measurement

A matching `EV_COMMAND_RESPONSE` with `SILENT_PUSH` carries a `silentContent` object, sometimes JSON encoded. Decode at most two layers. Require a matching vehicle, an explicit boolean outcome and an exact pending reference to resolve a control. An early reply can precede the POST receipt, so temporarily keep a bounded set of outcomes and match when the ID is known. A new command replaces the previous pending reference.

A `SUBS_NOTFN` can confirm all supported controls when GM supplies an explicit final status, a matching action and the exact live request ID. Accept a direct request ID or extract it from the validated GM history path. If both are present, require agreement. A push URL is data only. Never follow it or match a transport message ID. Horn and lights share an action, so only the pending request disambiguates them. A notification from another client can appear in history without completing an HA request. The history summary uses fixed command and status labels even with payload capture disabled.

A successful lock request describes what GM reported about a command. Current lock and window positions require independent measurements. Likewise, valid EV measurements can update sensors even when no command is pending. A successful EV refresh acknowledgement without readings is insufficient to complete that read via push.

## Prefer push and bound the fallback

The integration avoids redundant requests and vehicle wakeups. A connected receiver suppresses command status checks, even if an individual push is missed. While disconnected or disabled, a pending control with a trusted status link can issue a GET every six seconds until its original 90-second deadline. Reconnecting pauses checks. Disconnecting again uses the time remaining. A timeout means completion is unknown. Never repeat the control request.

EV refresh has no status link. The `moreInfo` flag alone triggers no lookup. A zero full-read interval disables scheduled full reads. The optional stored read after a matching charging hint has a separate switch and one-minute limit.

## Charging controls in 0.5.12

For an eligible `evTargetChargeLevelUpdate`, recognize the fixed GM EV v3 target path for this VIN as a capability. Use the app percentage screen's GM One `performSetChargingSettings` operation with the selected EV session. Include the VIN suffix and refresh trigger and omit `noMetricsRefresh` for target changes. The [community report](https://github.com/BigThunderSR/homeassistant-addons-onstar2mqtt/issues/1662) describes similar request fields on a different vehicle. The v3 percentage body remains unverified. Never try a second write through another endpoint.

Charge now uses `chargeOverrideRequest.mode` set to `CHARGE_NOW` on a recognized v3 or legacy override route. Never convert this button into a profile or schedule write. Unknown or missing routes for these new catalog entries remain unavailable. The vehicle details read exposes the missing route names without storing their URLs.

EV controls can accept a matching push for 240 seconds from submission. This extends only passive tracking beyond the original 90-second GET budget. A fresh target or charging state can establish what the vehicle reported independently of the request result. Keep the requested value and comparison in memory, use only newly supplied timestamped fields, and clear on replacement or unload. Avoid an extra vehicle query or an optimistic sensor update. All new writes and response formats have fixture coverage only.

## EV session compatibility in 0.5.13

On the test Equinox, the official app could change the target while 0.5.12 returned HTTP 403 and a failed EV push. Neither response identified the reason. Static inspection of myChevrolet 8.24.0 build 8209 showed a version derived from both values, the query key `vehicleVIN`, a session-scoped `sid`, and a longer-lived `pid`. HA generates independent random labels for the EV session and vehicle client. The selected vehicle ID links the request to the architecture in the login response. Use `unknown` when metadata is absent and reject ambiguous or conflicting identities. No second target endpoint is attempted.

Match push outcomes by live reference. Record only recognized authorization codes in the summary when a denial arrives after an HTTP failure. Never associate an uncorrelated message with the last control based on timing. An official app change may produce no HA notification. This observation does not establish GM's delivery rules.

## Catalog-selected charge limit in 0.5.14

The test Equinox still returned HTTP 403 on GM One in 0.5.13. This release supersedes the 0.5.12 rule that treated the v3 URL only as a capability marker. Android 8.24.0 includes a separate mobile command client for `setTargetChargeLevel`. Its service passes a numeric `targetChargeLevel` option, but the shared POST helper reads a separate body property. Static inspection did not establish how the percentage reaches the wire. The single-field JSON body is an experimental assumption. The official percentage screen still dispatched GM One in the inspected build.

Select EV v3 only for an eligible `evTargetChargeLevelUpdate` or `setTargetChargeLevel` with a recognized target URL for the authorized VIN. Reject conflicting paths and preserve the previous GM One path for compatible vehicles. Check the catalog again at submission. Only a fixed route label is cached for display. Never use the cached value to authorize a write, transmit an entitlement flag, or retry through the other transport.

Use GM's mobile command receipt and request ID for v3, as for Charge now. A successful acknowledgement or an echo of the requested percentage cannot establish a new measured target. Check fresh telemetry separately. The live v3 request and reply remain unverified.

## GM One charge limit and EV session updates in 0.5.15

The test vehicle returned an immediate HTTP 403 through EV v3 in 0.5.14. Restore the GM One percentage path used by the Android screen. A recognized VIN-specific v3 URL is a capability marker only. Keep conflict, eligibility and additional authorization checks. Never fall back to another write. Derive the route label from current controls when restoring old snapshots.

The Android vehicle mapper derives entitlements from device permissions for the selected VIN. Check the raw record before the diagnostic projection removes IDs. Respect an explicit disabled `EV_DEFAULT_CHRG` even if the list also contains a grant. A missing or ambiguous grant stays unknown. The APK associates this entitlement with its v3 configuration. Unknown status alone cannot establish a GM One denial. Never add a permission flag to a request.

GM One responses can carry a replacement session token. Accept the header only from the pinned EV origin on a successful, validated response. Prefer it to the session login body. Keep a response from a superseded session from replacing a newer one. An invalid renewal discards the session while preserving the accepted command result or measurement. A refusal invalidates the session without replay.

Use JWT `exp` only to schedule cache invalidation, with a 30-second margin. Opaque tokens or tokens without expiry retain the 30-minute fallback. An unchanged header cannot extend that fallback. Only the next independent operation can open another session. There is no background keepalive. GM enforces authorization. The account login flow and scopes are unchanged. No evidence establishes that token rotation caused either 403.

## Distinguish EV session setup from charge-limit submission in 0.5.16

On the test Equinox, 0.5.15 reported a partial read with cached charging data and then failed to open the EV session for a target change. The recorded message cannot distinguish a connection problem from a rejected session response. The target submission was never reached. The earlier HTTP 403 during submission remains a separate issue.

Use the same fixed session labels for reads, explicit refreshes and commands. Keep GM login responses, decoder exceptions and credentials out of diagnostics. Preserve validation, cached values and timestamps. A stored read can exercise session setup without issuing a charge command.

## Normalize GM One session expiry in 0.5.17

The test Equinox reported an unrecognized expiry format on 0.5.16. This pinpoints the local check on the JWT `exp` claim. The original representation is unknown. Test both seconds and milliseconds as numbers and plain decimal strings, including replacement headers. Expose only the format label on the command catalog, preserving the existing `jwt` and `fallback` labels.

Use positive seconds below 10 billion and 13-digit milliseconds. Reject ambiguous magnitudes, non-finite values, booleans and malformed strings. Only a missing claim or opaque token uses the existing 30-minute fallback. Convert to seconds before applying the 30-second margin and scheduling expiry on the monotonic clock. Keep the next-operation renewal behavior and avoid replaying requests.

## Request privileged access only for an eligible charge-limit change in 0.5.19

The test vehicle's ordinary 0.5.18 exchange omitted `priv`. The app checks a mobile grant and has a regional PIN policy that HA does not receive. A missing grant is one possible explanation for the 403. The change is an experiment with offline coverage. It does not establish that GM will grant this scope or accept the target.

Use a submitted target as HA's trigger. Recheck live eligibility, route and vehicle restrictions before requesting broader access. Never trigger it on sign-in, renewal, discovery, telemetry, a 403 or another command. Honor any additional authorization requirement. No PIN collection or change to the browser scopes.

Reuse an exact grant on the current token or request a separate mobile token once under the account lock. Require a usable token for the selected VIN and an exact `priv` entry in GM's response before proceeding. Keep any separate bearer and GM One session local to this operation. Discard them even after a denial. Never resubmit the target. The normal token and session stay independent. Catalog labels describe outcomes and cannot enable controls.

## Report the GM mobile token scope in 0.5.18

On the test Equinox, 0.5.17 restored charging reads using a millisecond expiry. GM still rejected the charge-limit submission with HTTP 403. The Android EV connection flow checks for `priv` in the mobile session. The denial does not identify which check failed.

Read only the `scope` field returned by a successful GM mobile token exchange. Check for an exact, case-sensitive `priv` entry. Missing, empty or malformed scope data stays unknown. Never infer a grant from requested scopes, JWT claims, command eligibility or a previous session. Keep the label separate from vehicle permissions. It must never enable a command, change the requested scopes or cause a new exchange or retry.

## Use the measurement clock

Push and HTTP responses may arrive out of order. For direct EV push, require one unambiguous result with a vehicle ID, a plausible timestamp and valid state of charge. Ignore duplicate or stale measurements. Protect a newer GPS fix even if other fields are newer in the incoming record.

A matched final status response can contain only a subset of readings. Accept recognized fields with valid units and values. Undated status fields may update values while retaining prior measurement clocks. Their age is unknown. A missing field must not erase an unrelated reading. Reject conflicting vehicle identities and avoid changing readings on failed commands.

## Keep capture separate from processing

Use the original delivery or matched status body for validation. Never use history as the source of sensor updates. A malformed message should be counted and skipped without dropping the receiver. The HA push event contains metadata only. Status checks do not emit push events.

History retains up to 50 entries across restarts. Capture defaults off. With capture enabled, all new Firebase deliveries retain the full decoded message so unknown event codes and correlation fields can be investigated. Keep copies bounded and separate from authentication state. Only the private journal marks the new format. Legacy payloads stay filtered. Matched final HTTP status replies keep the narrower unredacted `results` rule. Turning capture off clears saved payloads and retains summaries. The separate vehicle snapshot can still include GPS. See [Security and privacy](SECURITY.md) before changing these boundaries.

## Reuse vehicle details

GM supplies capability information alongside command eligibility. Extract selected fields during normal reads and validate them again on cache restore. Keep personal account sections out of the snapshot. An absent diagnostics list means unknown support. An explicit empty list has count zero. A listed diagnostic indicates a capability. Establishing current vehicle state requires an actual measurement.

## Enroll only the HA contact

The myChevrolet 8.24.0 notification editor supports a single-type POST with a contact detail ID. Its body includes `enabled: true`. Require the category to be explicitly enabled already and scoped to the selected vehicle. The app also has a bulk update and a trip toggle without a contact ID. Do not use those fallbacks. A Firebase token alone cannot select GM's notification preferences.

Match the device UUID and Home Assistant label on one app contact. Reject duplicate or shared identifiers and changes in the signed-in profile. After each write, compare the next directory with the expected single change. Stop on missing confirmation, a changed destination, a stale plan or a GM cooldown. Do not attempt to restore another device's settings. The undisclosed behavior of GM's backend still needs live verification.

Start enrollment alongside the listener for new receivers and upgrades. Store a marker in the identity-bound push record before sending a change. An interrupted write is ambiguous, so do not replay it on subsequent setup or reauthentication. Keep push delivery independent of the outcome, payload capture and polling. Adding new categories requires a review of scope, consent and upgrade behavior.

## Match device-specific notification editors in 0.5.21

The 0.5.20 test returned a verified diagnostic alert change, a monthly trip flag and no active individual trip entry. Several categories had unverified scope. The 8.24.0 app reads the active list by VIN and filters app contacts by device address. It includes the VIN for Vehicle rows and omits it for Customer rows. Allow the latter only with explicit Customer scope, no conflicting VIN, an already enabled category and a unique HA contact. Always distinguish the contact's reported flag from eligibility to edit it.

Trip Insights has its own toggle. With a device contact it uses a one-item PUT with the selected VIN, category code and one destination. The no-contact fallback changes the shared preference. Its separate onboarding operation defaults monthly on and individual off. Never send either broad operation. Use the client's ALL status filter as a supplemental read-only check for missing categories. The normal app screen requests ACTIVE. Keep discovery data out of registration decisions and writes.

The GM One EV notification screen uses the session person and vehicle IDs and filters push contacts by installation ID. Require the returned contact number to match HA before setting one alert. Preserve news and the scheduled reminder. Check each readback before continuing. Preserve cooldowns, bound outcomes to known labels and avoid persisting session identity. These new paths have offline coverage only.

Upgrade a successful 0.5.20 record once. Revisit previously unlisted, unscoped or missing-contact categories and check separate EV alerts. Preserve previously enrolled choices, avoid retrying ambiguous writes, and store the policy version before a write. Neither enrollment nor catalog discovery schedules recurring requests.

## Review a 0.5.21 receiver without changing preferences in 0.5.22

The Android trip toggle includes a category-level enable flag even when it supplies a contact ID. Theft uses the ordinary preference editor, which also sets that flag. The wider catalog on one vehicle contained both types outside the active list. A listed type, a contact ID or an absent status cannot prove activation would preserve the shared preference. Never turn the wider catalog into a write plan. Report the shared switch and HA contact flag separately.

A successful policy 2 record gets one read-only check. Skip both the ordinary category update loop and the EV update loop. Keep the independent EV write guard in place. Store a policy 3 snapshot so restarting does not replay the check. The read-only flag describes this pass only. Keep the existing rules for new receivers, direct 0.5.20 upgrades and interrupted writes.

The earlier prototype recorded charging alert flags but did not retain the complete reply. The inspected app sends the installation ID as `contactValue` on lookup and uses `contactNumber` for edits. Diagnostic reads can accept a matching value alone, case variations of a UUID or omitted success with validated results. Conflicting destinations, explicit failures and malformed responses still stop processing. Never promote these compatibility cases into authorization for a write. Keep error stages, reasons, category labels and HTTP status bounded on capture and restore.

## Compare contact identifiers without editing preferences in 0.5.23

On the test vehicle the 0.5.22 check found the individual trip and theft categories off while the HA contact flags were already on. The app's Trip Insights toggle and ordinary theft editor both include a shared enable switch. Repeating a contact update cannot establish phone isolation. Only summarize the other app flags from the existing catalog response. Missing or disabled contacts do not authorize a change.

In the inspected Android app, the EV settings query filters by device ID in `contactValue`. The UI reads the returned contact number for the setter. The 0.5.22 mismatch gives no evidence of the number's actual format. Keep the strict write path unchanged. For read-only reviews, accept a numeric or missing number only with a matching HA UUID on that contact. A matching general charging ID alone is insufficient. Reject conflicting UUIDs, multiple contacts and duplicate alert rows. A bad contact can invalidate one flag while a foreign vehicle or account invalidates the response. Never accept a replacement session token from a partial reply.

Completed policy 2 and 3 receivers get one policy 4 read-only review. Keep the underlying identifiers transient. Filter the new per-alert checks again when loading the snapshot. Restarting after the review must not re-register the destination, repeat the checks or replay any preference changes.

## Verify separate charging and installation UUIDs in 0.5.24

On the test Equinox, all ten 0.5.23 EV rows had a contact value matching HA and a different UUID as the contact number. That number matched the unique HA contact ID in the active CHARGING directory. The old rule rejected all ten before reading their flags.

For a read-only review, accept a different UUID only if it equals the CHARGING ID from this pass and the same contact's `contactValue` matches the installation. A matching `deviceId` alone cannot substitute for that value here. Continue to reject mixed contacts and conflicting identities. Report `matched_by: contact_value` with `number_matches_charging_id: true`. Never infer a flag from the match or use it for enrollment or write verification.

Completed policies 2 through 4 receive a one-time policy 5 review. The test vehicle also showed other app destinations enabled for both individual trips and theft while the shared categories were disabled. Leave both shared switches alone. A reported setting cannot confirm delivery to any receiver.

## Share the verified mobile grant after a charge-limit change in 0.5.25

This supersedes the single-command token lifetime in 0.5.19. The Android client stores the scope and expiry with the mobile session and checks for an existing grant. A charge target worked on the test Equinox with per-command authorization. Shared use in HA has offline coverage only.

Keep one in-memory mobile token per entry. Only an eligible target can trigger the upgrade. Validate the selected VIN, lifetime and explicit grants for all base scopes plus `priv` before replacing the token under the account lock. Preserve the existing token on an incomplete or refused upgrade. Honor account revocation and cooldowns. Other calls, including background reads, reuse the current grant. Normal renewal requests only the ordinary scopes. Never save the mobile token or request a background privilege upgrade.

Use the mobile generation to avoid pairing a new bearer with an old GM One session. Discard a late session if the mobile token changed during login. Check the target authorization again immediately before submitting. A 401 or 403 opening GM One for a target or submitting that target discards the rejected bearer without replaying the command. The next independent operation can renew normally.

## Compare the two scope responses in 0.5.26

On the test Equinox the 0.5.25 upgrade reported `priv` but omitted at least one required ordinary scope. HA stopped before sending the target. The old diagnostic labels could not identify the missing permission. The new comparison has offline coverage only.

Start a fresh comparison at each ordinary mobile exchange. Replace the privileged section on a new upgrade attempt. After validating the token and vehicle, record the filtered response before the scope checks can reject the replacement. Keep unavailable fields null. Limit every list to fixed names and keep the two JWT claims separate. A claim cannot substitute for a missing response permission. Keep the 0.5.25 authorization rules, avoid extra exchanges and exclude the comparison from the integration stores.

## Preserve actual mobile permissions in 0.5.27

On the test Equinox, GM reported `onstar gmoc user` for the ordinary exchange and added `priv` for the upgrade. Both responses omitted the requested `msso`. The 0.5.25 check incorrectly treated that omission as a lost permission. The revised comparison has offline coverage only.

Keep the existing requests. Require the selected vehicle, a usable lifetime, an exact `priv` grant and every permission in the current token's exchange response. Compare case-sensitive sets under the account lock, including any names omitted from the filtered diagnostic lists. Never substitute the requested list, JWT claims or the catalog for the response. When the ordinary grant is unreadable, stop before requesting an upgrade. A failed comparison preserves the current token and EV session. Clear the in-memory grant on renewal, rejection and removal. A successful upgrade keeps the shared-token behavior introduced in 0.5.25.

## Describe incoming Firebase events in 0.5.28

The test Equinox delivered an EV response and a lock subscription response. Android 8.24.0 also recognizes routes and codes for other messages. A route can identify a screen without identifying a particular event. A preference name alone cannot prove a subscription or delivery.

Keep the five explicit Firebase labels separate from classification and command validation. Use fixed names on receipt and restore, mark unfamiliar values as `unknown` and omit missing fields. Prefer the data envelope and never search message text or nested results for these labels. Preserve existing history without replay or backfill. Do not change enrollment, the automation event, polling or HTTP history to add diagnostic labels.

## 0.5.29 — Keep Digital Twin independent of commands and full reads

One opt-in cached GraphQL request can supply eight existing entities. Keep authentication on the authorized mobile session. Never request a live probe, fall back to vehicle commands, use the readings as a command acknowledgement, or enroll a new notification category for polling. Keep the minimal selection, per-field clocks, GPS fix time and trip-end time. Prefer an equally recent direct measurement. Never use a single response timestamp for all fields.

Choose exactly one timer from ignition on, active charging, then parked. Keep 2, 5 and 15 minutes configurable. A fresh comprehensive push can defer a read. Share cooldowns, respect Retry-After, back off transient failures and suspend denied access. Keep the existing full interval, alert-triggered reads and status checks independent. Test mode transitions, simultaneous push, malformed or partial responses, restart and timer cancellation before changing this behavior.

## 0.5.30 — Negotiate mobile permissions at login and renewal

This supersedes the charge-limit-only trigger in 0.5.19 and 0.5.25. The test vehicle reported HTTP 403 when submitting three eligible remote commands. Its last catalog showed an ordinary grant. That observation does not establish why GM refused the requests.

Use the existing serialized exchange at garage discovery and automatic mobile renewal. Obtain an ordinary grant before requesting the optional scope, preserving the 0.5.27 comparison against actual permissions, including any hidden names. Skip the second request for an unreadable ordinary grant or an existing `priv` grant. Require the same set of vehicles because discovery precedes vehicle selection. An upgraded token must remain usable beyond the 60-second renewal margin.

Install one winner per cycle. Never publish the intermediate token to other callers. Keep the ordinary grant on refusal, omission or an unusable upgrade. Propagate revocation and cooldowns. Keep both mobile candidates out of storage, logs and diagnostics. Do not retry the exchange from the charge-limit path or after a denied command. Preserve the charge-limit grant requirement. A GM permission never substitutes for eligibility, required verification or confirmation of execution.

## 0.6.0 — One account with multiple selected vehicles

Keep one account key, refresh-token owner, browser login and receiver registration. Accept additions only through authorized garage discovery. Never infer membership from a push or accept a manually entered VIN. Preserve the existing entry, vehicle identifiers, entity unique IDs and original snapshot and history paths. A single-car entry needs no conversion. Never silently drop an existing car after incomplete discovery. Confirm explicit removal and restrict cleanup to its VIN and entry.

Use independent clients, controls, caches, histories, EV sessions and timers. Apply the longest current cooldown across the account. Initial setup applies the chosen polling settings to each selected vehicle. Later additions start on demand. Bind additional polling and cabin defaults to VIN so changing order cannot move a setting to another vehicle.

Choose one destination before processing a shared push. Skip unidentified, conflicting and unselected messages in a managed garage, including after downsizing. Keep the legacy capture behavior for unchanged single-vehicle entries. Preserve the event schema and identify the vehicle by its push entity. The account ID alone cannot distinguish vehicles. Verify the upgrade, a renamed entity, routing with capture on and off, reload, primary removal and isolation with synthetic garages before releasing.

## 0.6.1 — Keep the odometer consistent across GM sources

On the test Equinox an HTTP refresh supplied the same cumulative distance as the last Digital Twin trip. Removing the superseded trip exposed an older health value because the HTTP result lacked a push label. The later Firebase copy correctly counted as a duplicate. The regression and fix were tested with synthetic fixtures.

Compare current EV and health distances regardless of delivery method. Use their field clocks to break ties. Retain a higher trip-end reading when direct sources lag, including after reload. Use the same source for the displayed distance and metadata. Apply these rules only to cumulative distance. Do not add a persisted lifetime maximum or replay old notifications.

The myChevrolet 8.24.0 boundary alert flow reads saved areas and per-vehicle notification settings. Its device toggle preserves contact IDs, filters out the current device and adds it back when enabled, then submits the whole recipient list. A concurrent phone edit could be lost. No isolated add-device operation was confirmed. Keep boundary membership read-only and separate from general preference enrollment. Existing Firebase label handling does not prove delivery.

## 0.6.2 — Separate event evidence, measurement clocks and read health

A charging alert can arrive without a notification type. Map the two observed GM codes to existing automation labels. Keep the matching vehicle and optional read checks in place. A strictly newer unplug supersedes stale charging state for display and timer selection only.

A short drive can fit between two parked checks. Use the existing Digital Twin session end and cumulative kilometres for a separate completion event. Require both to advance from a saved baseline. Never synthesize ignition transitions, assume exactly one drive or replay the first report. Do not request more data to fill the gap.

Save a private per-vehicle deadline so frequent restarts cannot defer daily full reads indefinitely. Preserve the configured intervals, zero-disable behavior and GM cooldowns. Consume at most one overdue slot. Track full read outcomes separately from valid Digital Twin responses and receiver reconnects. These counters describe the current integration run and require no payload storage.
