# Security and privacy

This integration can send real vehicle commands. Use an account and vehicle you are authorized to manage. Restrict access to HA, its network, automations, dashboards and voice assistants. Use a protected connection for sign-in. Check who can access location data and operate remote controls.

## What is stored

| Data | Handling |
| --- | --- |
| GM password and MFA | Entered on GM's sign-in page. The integration does not request or save them. The one-time callback is sensitive. |
| GM session | Short-lived access tokens stay in memory. To reconnect after restarts the integration saves the refresh token and account subject in a private HA store. |
| Vehicle and device | HA config entries and registries contain vehicle identifiers, a generated device ID, options and an account identifier derived from the login subject. |
| Push receiver | A separate private HA store holds installation-specific Google credentials, receiver keys, destination token when available and registration status. The destination is sent to GM along with the account email and this device's identity during enrollment. |
| Readings | The local snapshot can include last reported GPS coordinates, vehicle health and supported controls. HA history, logs, dashboards, automations and backups can retain data independently. |
| Full read schedule | A private per-vehicle store holds the interval and next deadline. Disabling the schedule or removing the vehicle clears it. |
| Vehicle details | The controls snapshot includes selected capability data such as equipment codes, permissions, supported diagnostics, feature flags and command metadata. The integration excludes the OnStar account section, postal address, device IDs and command URLs. |
| Notification history | Up to 50 entries with timestamps, vehicle match, refresh outcome, recognized Firebase event, service, route, type, command and status labels, optional numeric EV rejection codes (401 or 403), and a private deduplication fingerprint. Capture is off by default. |

Optional Digital Twin polling can increase the frequency of location, ignition and charging history. The snapshot stores selected measurements and timestamps, including GPS when available. This works independently of notification payload capture. The integration discards raw GraphQL responses and error messages. Turning off polling leaves previously saved readings and HA history intact.

In 0.6.2 the snapshot retains the latest accepted trip-end time and odometer sample for deduplication. The Vehicle data status sensor can reveal the last trip time. The `chevy_trip_completed` event exposes the end time, change in kilometres and local HA entity and entry IDs even with capture off. Activity may be visible to listeners and in automation traces. The event excludes coordinates, VIN and GM trip identifiers.

Starting in 0.5.28, a person who can read Notification history can see recognized Firebase labels even with capture off. An alert label and its time may reveal activity such as a trip or theft alarm. The summary filters both incoming and restored values against fixed lists. Unknown strings, message text, URLs, trip IDs and coordinates stay out of the summary.

**Multi-vehicle privacy in 0.6.0.** All selected cars share an account, authorization and receiver. Treat access to the integration as access to every selected vehicle. Capture is an account-wide setting. Adding a vehicle while capture is on includes its future matching messages. Once multiple vehicles have been selected or the original vehicle has been replaced, deliveries must identify exactly one selected VIN before storage or event publication. Previous history is retained. No phone destination is removed when deselecting a car.

When **Save notification payloads** is enabled, routed Firebase messages are saved without masking fields. A single-vehicle entry that has never changed membership still includes unknown and unmatched notifications. A delivery can contain precise locations, VINs, URLs, message and request identifiers, free text or secrets. Anyone who can read Notification history can inspect these fields. Do not share the sensor or payload publicly. Disable capture before upgrading if you do not want these details stored.

The saved copy comes from the decoded delivery. It excludes receiver credentials, callback context and transport headers held separately by the client. The integration excludes the notification list from HA Recorder and sends only metadata in its custom push event. A private history store persists the payloads across restarts. HA state listeners, backups and external software can make independent copies.

HTTP status checks keep their original filtering. With capture enabled, matched final replies can include unfiltered `results` with private data, while identifiers and unknown fields outside `results` remain masked. With capture off, no status history entries are added.

Disabling capture removes saved payloads from notification history. Selected vehicle readings and GPS coordinates from push or status checks can still update the usual vehicle snapshot, entities and their Recorder history. The integration never replays notification history to update a vehicle. It compares request references in memory for command confirmations.

The integration requests private file permissions and atomic writes for its HA stores. This does not encrypt the contents. Protect the entire HA config directory, including `.storage`, and secure your backups. Do not run two copies of a restored receiver.

## GM mobile scope diagnostic

Starting in 0.5.30, HA automatically requests broader GM access at sign-in and when renewing the mobile token. Background activity can trigger renewal even if no one uses a remote control. A granted `priv` scope is shared by reads, push management and commands. Restrict access to HA and its automations. The ordinary token remains available during negotiation. HA keeps only the selected mobile token and GM One session in memory. The private refresh-token storage and browser permissions are unchanged.

The GM command catalog exposes fixed labels for the current scope (`gm_priv_scope`), latest automatic check (`gm_priv_request`) and last charge-limit authorization check (`charge_limit_priv`). HA history may retain these labels. The integration keeps them out of the vehicle snapshot and token store. It never logs or saves the raw response scope for these diagnostics.

Starting in 0.5.27, HA keeps the complete set of granted permission names in memory alongside the current mobile token. The upgrade must include `priv` and preserve every granted permission, including names outside the five shown in HA. A missing or unreadable grant blocks replacement. HA excludes the full set from logs, entities and storage.

`gm_scope_diagnostics` exposes only the five recognized scope names for the ordinary and privileged exchanges. It filters the response and the unverified JWT `scope` and `scp` claims independently. Recorder and history may retain the sensor attributes. The comparison contains no raw tokens, unknown scope strings, vehicle identifiers or other claims. For troubleshooting, share just this attribute.

## GM One EV sessions

Only the GM One HTTPS origin can supply EV session updates. The integration keeps these tokens in memory and excludes them from response metadata representations, HA sensor attributes and stored snapshots. Local JWT expiry parsing only determines when to discard a cached session. It never grants access. The command catalog shows a fixed permission status, session source, expiry method and change flag. The EV session labels clear on reload. The selected VIN is matched before discarding permission record identifiers.

## Client settings and account separation

The repository includes the shared OAuth client identifiers and the Firebase Android app settings from myChevrolet 8.24.0 for automatic registration. [Firebase documents the role of client API keys](https://firebase.google.com/docs/projects/api-keys). GM manages the project and its restrictions. This project cannot verify those restrictions or guarantee continued access. No personal login, service account, server key or pre-registered receiver is required in the source.

With push enabled, the integration attempts automatic enrollment for eligible vehicle alerts, including trip and location alerts, on setup or upgrade. The integration sends a single HA contact ID per change. It checks other destinations in memory during verification. Contact lists, contact IDs and preference responses are excluded from storage, logs and entities. The private push store and diagnostic sensor retain category codes, scopes, HA delivery flags and enrollment outcomes. In 0.5.21 a customer-scoped alert may deliver events for other vehicles on the account to HA. The GM One person ID stays in the in-memory EV session and is sent only to the pinned GM One service for device-specific EV alert settings. The device-filtered EV response cannot establish what other devices received. This is separate from notification history, which can include sensitive trip details when payload capture is enabled.

The 0.5.24 review of a completed enrollment from 0.5.21 through 0.5.23 reads notification preferences without editing them. The sensor and private store expose only known status labels, contact availability and delivery flags, plus a bounded EV failure reason, stage and optional HTTP status. The review also records fixed identifier types, comparisons and an aggregate flag for other app destinations on individual trip and theft preferences. It omits raw exception text, GM responses, contact IDs, destination addresses and phone labels. Comparing the EV contact number with the unique HA charging contact ID happens in memory. The comparison never authorizes a write.

Enabling push creates a separate destination on your GM account. The integration targets only its own device ID. GM's behavior with multiple receivers is unverified. Turning push off pauses listening and keeps the saved registration. Removing the config entry requests removal of the matching HA destination at GM and clears the integration's local stores. That remote request can fail if the session has expired or GM is unavailable. Check GM notification settings afterward. Independently retained backups and Recorder history may remain.

## Reporting problems

Use private vulnerability reporting on GitHub if it is available. Otherwise, ask for a private contact method without posting sensitive details. For ordinary bug reports, include the HA version, integration version, vehicle model and a sanitized description. Never post a callback, access or refresh token, VIN, email, location, raw alert, network capture, receiver export, config directory or backup. Use synthetic fixtures in tests.
