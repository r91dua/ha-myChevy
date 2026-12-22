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
| Notification history | Up to 50 classified alerts with timestamps, vehicle match, refresh outcome and a private deduplication fingerprint. Capture is off by default. Enabling it includes unfiltered `results` in the sensor and the private history store. |

**Starting with 0.5.7, existing capture settings carry over.** When **Save notification payloads** is enabled, all new notification types can expose everything GM sends within `results`, including precise locations, vehicle identifiers, schedules, free text and potentially secrets. Anyone able to read the sensor's `notifications` attribute can inspect that data. Do not share the payload publicly. Disable capture before upgrading if you do not want these details stored.

Outside `results`, the integration filters the decoded payload on arrival and reload. Request references (`ref`), message text, VINs and sender IDs in the surrounding message stay masked. The integration excludes the notification list from HA Recorder and keeps payloads out of its custom push events. Turning capture off clears payloads from the integration's history, including after an interrupted shutdown. It cannot erase previous backups or copies collected by other software.

Starting with 0.5.9, capture also includes matched final HTTP command status responses in the same 50-entry history. The same filtering and unredacted `results` rules apply. With capture off, status response bodies are processed in memory and no status history entries are added.

Disabling capture removes saved payloads from notification history. Selected vehicle readings and GPS coordinates from push or status checks can still update the usual vehicle snapshot, entities and their Recorder history. The integration never replays notification history to update a vehicle. It compares request references in memory for command confirmations.

The integration requests private file permissions and atomic writes for its HA stores. This does not encrypt the contents. Protect the entire HA config directory, including `.storage`, and secure your backups. Do not run two copies of a restored receiver.

## Client settings and account separation

The repository includes the shared OAuth client identifiers and the Firebase Android app settings from myChevrolet 8.24.0 for automatic registration. [Firebase documents the role of client API keys](https://firebase.google.com/docs/projects/api-keys). GM manages the project and its restrictions. This project cannot verify those restrictions or guarantee continued access. No personal login, service account, server key or pre-registered receiver is required in the source.

Enabling push creates a separate destination on your GM account. The integration targets only its own device ID. GM's behavior with multiple receivers is unverified. Turning push off pauses listening and keeps the saved registration. Removing the config entry requests removal of the matching HA destination at GM and clears the integration's local stores. That remote request can fail if the session has expired or GM is unavailable. Check GM notification settings afterward. Independently retained backups and Recorder history may remain.

## Reporting problems

Use private vulnerability reporting on GitHub if it is available. Otherwise, ask for a private contact method without posting sensitive details. For ordinary bug reports, include the HA version, integration version, vehicle model and a sanitized description. Never post a callback, access or refresh token, VIN, email, location, raw alert, network capture, receiver export, config directory or backup. Use synthetic fixtures in tests.
