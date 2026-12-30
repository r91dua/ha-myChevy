# How Chevrolet On Demand works

Start in [custom_components/chevy_on_demand](custom_components/chevy_on_demand). Each configured vehicle has an `OnDemandCoordinator`, a `VehicleClient`, a `PushManager` and a `CommandManager`. The entities read the same `Snapshot`. See [Decisions](DECISIONS.md) for the reasons behind the behavior and [AGENTS.md](AGENTS.md) for the change checklist.

## Account and vehicle boundaries

One config entry owns one verified GM account. `garage.py` interprets older entries as a one-car garage. The first coordinator remains `entry.runtime_data` and exposes all selected coordinators through `garage`, keyed by VIN. The six platforms iterate that mapping. A single `GMAuth` serializes renewal. Each client has independent GM One sessions. Every coordinator observes the longest active account cooldown.

The first push manager owns the only FCM listener. It mirrors connectivity and serializes notification enrollment across the selected vehicles. Other managers persist separate enrollment summaries without credentials. In managed garages `delivery_vin` selects a single recipient before history capture, deduplication, event publication or command correlation. The normal vehicle checks still run on that delivery.

Changing membership commits the new selection and any pending additions or confirmed removals together. The reload performs local cleanup before forwarding platforms, restores each cache, and does one initial read per addition. The original storage anchor keeps old paths from being reused by another VIN. When removing the first car, the next car keeps its own cache and inherits the existing receiver with its own preference summary.

## Setup and data ownership

| Responsibility | Where to look |
| --- | --- |
| Browser sign-in, vehicle selection, options and reauthentication | `config_flow.py` and `gm_auth/` |
| Mobile scopes and charge-limit authorization | Login discovery and later callers share `GMAuth.access_token`. Under its lock, `_exchange` obtains the ordinary grant, calls `_prefer_priv` when appropriate and installs one winner. Only this installation advances the session generation. `charge_limit_token` checks the current grant without requesting another. |
| Scope comparison | `GMAuth` compares the full sets of permissions reported by GM for the current and proposed tokens under the account lock. `gm_auth/scope_diagnostics.py` filters the separate display lists to known names. `sensor.py` exposes a copy in the GM command catalog. |
| Config entry migration, restoring state, starting and stopping services, removal | `__init__.py` |
| GM requests, advertised commands, allowed routes, receipts and status links | `http.py` and `vehicle.py` |
| GM One session expiry, header updates and vehicle architecture validation | `ev_session.py`, `VehicleClient._ev_session` and `VehicleClient._accept_ev_header` |
| Vehicle details selection, permission filtering and diagnostic names | `vehicle_details.py`, called by `vehicle.command_support` and revalidated in `snapshot.py` |
| Stored reads, explicit EV refresh, cooldown and publishing readings | `coordinator.py` |
| Full read schedule | `full_poll.py` owns the private deadline and outcome counts. The coordinator reuses HA scheduling, listener cancellation and debouncing. It supplies the remaining delay only while scheduling and advances the deadline only in the interval callback. |
| Cached Digital Twin reads | `twin_poll.py` owns the per-vehicle timer, mode and backoff. `VehicleClient.digital_twin` submits the query in `digital_twin.py`. The parser returns only validated, dated entity values. |
| Command submission, early replies, pending request and disconnected checks | `commands.py` |
| Comparing requested battery targets and active charging with fresh measurements | `charge_check.py`, shown on Last remote command by `sensor.py` |
| GM notification contact matching, single-category transport and one-time enrollment | `notification_preferences.py`, `push_api.py` and `enrollment.py` |
| Read-only notification review and fixed diagnostic fields | `enrollment.py` selects the upgrade path. `notification_preferences.py` separates the category and contact switches. `notification_diagnostics.py` filters errors and catalog details on capture and restore. |
| EV contact comparison and diagnostic filtering | `ev_contacts.py` compares the identifiers on one returned contact. Only the read-only path can use these comparisons. |
| Device-filtered GM One charging preference reads, form updates and verification | `ev_notifications.py` with the same EV session and coordinator request lock as vehicle reads |
| Google enrollment, GM registration, decoding and listener lifecycle | `google_receiver.py`, `push_api.py`, `push_client.py` and `push.py` |
| Notification classification, Firebase history labels, optional payload copies and bounded history | `notifications.py`, `firebase_details.py`, `payload.py` and `notification_history.py` |
| EV fields, health diagnostics and cache serialization | `ev_metrics.py`, `telemetry.py` and `snapshot.py` |
| Display and actions | HA platform modules such as `sensor.py`, `device_tracker.py` and `button.py`, with `units.py` and `controls.py` |

`storage.py` separates the private session, push registration, vehicle snapshot and notification history. Setup restores readings and history before loading the platforms. A new entry requests an initial read. A restart restores the cache without replaying commands. Unload stops command tracking and the receiver and flushes history. Removal also attempts to unregister this HA receiver and clears local stores.

## Follow a reading

1. **Stored data.** Manual and scheduled reads call the coordinator. Each source has its own freshness and errors. A partial read can retain cached fields. A matching charging hint may request a stored read when enabled, at most once per minute.
2. **Explicit EV refresh.** The coordinator generates a reference before calling `VehicleClient.metrics(refresh=True)`. Either the HTTP reply or a matching push can arrive first. This query has no command status monitor.
3. **Firebase delivery.** `PushManager._receive` deduplicates delivery IDs, classifies the message and emits a metadata event. `command_push.subscription_reply` validates silent subscription results for EV and non-EV controls. `CommandManager.confirm` checks the action and request ID, including replies that arrive before the POST receipt. `ev_push.ev_response` validates a matching silent response from the original delivery. The reference can confirm a request. Valid readings go to `async_apply_ev_push` independently of confirmation.
4. **Command status.** `CommandManager` can check a pending command when push is offline. `VehicleClient.command_status` checks the returned request ID. `status_poll.status_sections` checks vehicle identity along known response paths. Successful or partially successful replies can supply readings to `merge_status`. A status alone leaves measurements unchanged.

5. **Charge limit routing.** `vehicle.command_support` checks catalog eligibility and recognized paths. `vehicle_details.charging_permission` checks the selected VIN before filtering the permissions. `VehicleClient.send` rechecks the catalog and sends a single GM One target request. Charge now keeps its separate override transport. The GM command catalog sensor combines the controls snapshot with fixed labels from the last in-memory EV session.

6. **Charging control responses.** The client checks the request and vehicle identity before passing immediate readings to the coordinator. `status_poll.py` shares field validation and clock checks across immediate and polled responses. A direct response uses the source `command_response` and bypasses notification history. `ChargeCheck` observes only fields supplied by fresh samples. It can remain active after GM reports command success.

Push and status updates share EV validation and merging in `ev_metrics.py`. The coordinator persists accepted changes and notifies entities. A telemetry update should leave the next scheduled health and controls read on its original schedule.

## Concurrency and time

- `request_lock` serializes outbound vehicle reads, commands and status checks. Push can arrive while a request is waiting on GM.
- `_snapshot_lock` protects the final comparison and cache write. Keep GM network waits outside it. Compare vehicle measurement times again before accepting an HTTP result. GPS has its own fix time.
- Use a monotonic clock for timeouts and rate limits. Use GM timestamps for measurement ordering and HA receipt time for display. Pending command references remain in memory only.

## Adding a measurement

Check the source, identity, units, range and timestamps first. Add shared validation in `telemetry.py` or `ev_metrics.py`, then map the relevant response shapes in `ev_push.py` or `status_poll.py`. Check cache restore in `snapshot.py` and the platform's unique ID and display units. A field visible in diagnostic history alone has no effect on a sensor.

Use [the fixtures](ha_tests) to exercise the entity and reload path. `test_native_push.py` covers push and status races, `test_chevy_on_demand.py` covers setup, readings and controls, `test_push_client.py` covers decoding and `test_privacy.py` covers sensitive data handling.

## Independent Digital Twin clocks

The timer shares the coordinator's outbound request lock and cooldown. While HTTP is in flight, Firebase can still publish. Under the snapshot lock, `Snapshot.merge_twin` compares each sample with the current EV, GPS and diagnostic clocks. A partial EV reply advances only the supplied fields in `ev_times`. A newer direct reading removes its corresponding twin value. The tracker and sensors display the winning samples. EV details and vehicle diagnostics keep their source-specific data.

For the cumulative odometer, `Snapshot.ev_odometer` selects between EV and vehicle health data. Both the sensor value and its freshness attributes use that decision. `Snapshot._merge_trip_odometer` retains a higher trip-end value through a stale direct read and cache restoration. Other fields keep their own timestamp rules.

The timer calls `async_update_listeners` without rescheduling full reads. It is stopped on disable and unload. The private snapshot accepts older files without the new optional keys. Test scheduler, parser, cache and UI behavior with `ha_tests/test_digital_twin.py`.

## Charging and completed drives in 0.6.2

`notifications.py` maps exact charge codes to existing alert types before capture. `firebase_details.py` allows those same codes through the incoming and restored summary filters. The push manager counts transitions back to connected after the initial connection.

`Snapshot.ev_sample` selects the winning field and its clock. The charging sensor and timer share `unplug_supersedes_charge`. The snapshot retains the original charging measurement.

A session-end odometer can be older than a live measurement. `Snapshot.observe_trip` tracks the last accepted end independently. Under the snapshot lock, the coordinator saves the new baseline before publishing `chevy_trip_completed`. A full read carries forward that baseline. Restore never fires an event. Test both the first load and reload with the fixture suite whenever HA scheduling changes.
