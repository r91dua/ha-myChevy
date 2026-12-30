# ha-myChevy

**Chevrolet On Demand** is an experimental Home Assistant integration built for personal use. It has been tested on **one vehicle only, a 2025 Chevrolet Equinox EV**. It is an unofficial project with no affiliation with General Motors, Chevrolet or OnStar.

The integration reads vehicle data from GM, can listen for push notifications and offers remote controls when GM reports that they are eligible. It uses undocumented services that may change or stop working. Starting with 0.6.0 you can select multiple authorized vehicles under one GM account. Multi-vehicle behavior has been tested with simulated responses only.

> **Before installing**
>
> Some controls can unlock a real vehicle, start climate control or change charging. Restrict access to Home Assistant and review the [security and privacy notes](SECURITY.md). Use the vehicle or official app to verify anything important.

## What has been tested

| Feature | Evidence and limitations |
| --- | --- |
| Battery level, estimated range and charging state | A manual read returned these values on the test Equinox EV. GM's stored data can be stale. |
| Digital Twin | One combined lab query on the test Equinox EV returned seven usable readings. Voltage was unavailable while unplugged. Adaptive scheduling and handling overlapping replies were tested with simulated data. |
| Direct push | The test Equinox EV received an EV refresh with telemetry and a successful door lock notification. Matching pending commands was tested offline with simulated replies. Unsolicited charging alerts and simultaneous delivery to a phone remain unverified. |
| Other readings | Plug status, charge limit, ignition, tire pressure, odometer, location and diagnostics depend on the vehicle and the response from GM. |
| Charge limit and Charge now | Earlier charge-limit attempts returned HTTP 403. On 0.5.16 the test Equinox reported an unrecognized EV session expiry format before submission. The 0.5.17 parser and Charge now have only been tested with simulated responses. |
| Doors and windows | Lock and unlock are commands. This integration has no verified sensor for current door lock or window position. A completed command does not establish the current state. |
| Other vehicles and accounts | Untested. A different model, region, subscription or account may behave differently. |

<!-- ha-marketplace:exclude-start -->
## Install from GitHub

[![Open Chevrolet On Demand in Home Assistant Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=r91dua&repository=ha-myChevy&category=integration)

**Home Assistant 2026.11 or newer** includes Marketplace. This project is available as a custom repository. Use the button above or follow these steps.

1. Go to **Settings → Marketplace → Add from link**. Connect GitHub if asked.
2. Enter `https://github.com/r91dua/ha-myChevy`, choose **Add**, and select **Integration** if asked for the type.
3. Open **Chevrolet On Demand** and install the latest stable release. Restart Home Assistant if prompted.

**Older HACS installations** on Home Assistant 2026.10 can use [this HACS link](https://my.home-assistant.io/redirect/hacs_repository/?owner=r91dua&repository=ha-myChevy&category=integration) or **HACS → ⋮ → Custom repositories**. Add the same URL as an **Integration**, download the latest release and restart Home Assistant.

For manual installation, copy only `custom_components/chevy_on_demand` from the [latest release](https://github.com/r91dua/ha-myChevy/releases/latest) into the HA configuration directory under `custom_components/` and restart. Use Marketplace or HACS for managed updates.
<!-- ha-marketplace:exclude-end -->

## Set up Chevrolet On Demand

If you already have a configured vehicle, keep its existing entry and skip the sign-in steps. To switch from a manual copy, install the same integration through Marketplace and restart when prompted. The integration domain and private storage keys are unchanged.

1. After installation, open **Settings → Devices & services → Add integration → Chevrolet On Demand**.
2. Open the GM sign-in link in a desktop browser. Open the browser's Network panel and enable **Preserve log** before signing in. Complete the login and MFA on GM's site.
3. Find the redirect beginning with `msauth.com.gm.mychevrolet://auth` in the request list or the final redirect's Location header. Copy the complete URL from this attempt into Home Assistant's **Authorization callback** field. The browser may say it cannot open the app. Keep the callback private, clear the clipboard and close the Network panel. Never share a network export.
4. Select one or more vehicles, display units and data preferences. Each selected vehicle gets one initial read and the chosen polling settings. **Push is enabled by default for a new setup.** This includes [automatic alert enrollment](#automatic-notification-enrollment). Uncheck it before submitting if you do not want another receiver registered with GM. Leave **Full vehicle data interval** at `0` for on-demand reads.

Change options under **Settings → Devices & services → Chevrolet On Demand → Configure**. Older entries may need push enabled manually. Disable the old standalone Chevrolet Push listener before using this integration.

### Add another vehicle to an existing account

1. Install 0.6.0 or later and restart Home Assistant. Keep the current entry. There is no need to sign in again if your session is valid. Your existing device, entity IDs, options and saved data stay in place.
2. Go to **Settings → Devices & services → Chevrolet On Demand → Configure**. Under **After saving**, choose **Manage vehicles** and submit. This reads your GM garage. Only vehicles listed by GM and authorized for this session can be added. Each VIN can belong to one configured account.
3. Leave your current vehicle checked. Select the additional vehicles and submit. The integration reloads, so wait for pending commands to finish first. New vehicles get one initial read. Scheduled full reads and Digital Twin polling start off for later additions.
4. Check each device and its battery or fuel readings before using remote controls. For a second car, go back to **Configure → After saving** and choose its **Polling** option. The first vehicle’s schedule is on the main form. Each vehicle adds its own API traffic.

**Shared across the account** — sign-in, token renewal, push connection, charging-alert read preference, payload capture and display units. Each device has its own sensors, supported commands, cabin target, timers, saved readings, alert preferences and 50-entry notification history.

**Automations** — existing entity and device targets stay the same. For automations listening to `chevy_push_received`, filter on the specific vehicle’s **Push connection** `entity_id`. All vehicles share the same `config_entry_id`. Once the account has been configured for multiple vehicles or switched vehicles, only messages with one identifiable selected VIN are routed, even if you later return to one car. Ambiguous and account-wide messages without a VIN are skipped.

To remove a car, deselect it and confirm. This deletes only that car’s local entities, saved readings and notification history. Keep at least one car. Removing the entire integration entry removes every configured vehicle and attempts to unregister the shared receiver. If the garage request fails, the existing selection stays in place.

## Updates

Keep GitHub connected in Marketplace. Home Assistant [checks custom repositories for releases every 48 hours](https://www.home-assistant.io/integrations/marketplace/#custom-repositories). Review and install new versions in **Settings → Updates**, then restart if prompted. On older installations, use HACS to update. Choose a numbered release to follow stable versions. A commit to the default branch alone does not publish a new release.

## When data changes

- **First setup** reads the vehicle once. After a restart, HA restores the last saved readings. Check **Vehicle data status** and the time of the reading.
- **Read vehicle data** fetches GM's stored readings, health and command eligibility. **Refresh EV telemetry** explicitly requests a newer EV snapshot from the vehicle. Health and eligibility keep their previous values until the next normal read.
- **Full vehicle data interval** controls scheduled stored-data reads. Zero disables that schedule. Use 1440 minutes for a daily read. Setup, manual actions, push registration, alert-triggered reads and disconnected command status checks can still use the network. Frequent reads may trigger rate limits.
- **Read vehicle data after charging alerts** requests stored readings at most once a minute when a charging hint contains one matching VIN. Turn this off if you want to avoid these reads. EV telemetry in a command response is handled separately.

### Charging, completed trips and read health in 0.6.2

Update and restart HA with your existing entry. Keep **Save notification payloads** off if you only need the summaries, sensors and automation events. All of the changes below work with capture off. No new entities, GM subscriptions or requests per poll are required.

**Charging automations.** Listen for `chevy_push_received`. Filter on your **Push connection** entity ID, `vehicle_match: matched` and `kind: charging_hint`. Use `alert_type` to tell the two messages apart. The test Equinox received these codes without a `notificationType` field.

| GM event or service code | HA alert_type |
| --- | --- |
| `EV_CHARGE_START` | `charging.started` |
| `EV_CHARGE_COMPLETE` | `completed` |

For example, use this event trigger with your own entity ID to detect completion.

```yaml
triggers:
  - trigger: event
    event_type: chevy_push_received
    event_data:
      entity_id: binary_sensor.example_push_connection
      vehicle_match: matched
      kind: charging_hint
      alert_type: completed
```

An alert alone does not change a measurement. When a disconnected plug reading is newer than the reported charging state, **Charging state** shows `not_connected`. Its attributes show `inferred_from: plug_status` and the original `raw_charge_state`. The polling mode uses the same decision.

**Completed trips.** With Digital Twin enabled, listen for `chevy_trip_completed` and filter on your **Vehicle data status** entity ID. HA records the first trip end silently, then fires when both the reported end time and end odometer advance. The event includes `entity_id`, `config_entry_id`, `ended_at` (UTC) and `odometer_delta_km`. That distance can span several drives if GM skips reports. The event can arrive late and works even if ignition stayed off in HA for the entire drive. It leaves the ignition sensor unchanged and requires no Firebase subscription.

**Read health.** Check these existing entities after restarting. Counters and last successful read times start fresh on integration load.

| Entity | Attributes |
| --- | --- |
| Vehicle data status | `digital_twin_last_success`, `digital_twin_success_count`, `digital_twin_failure_count`, `last_trip_end` |
| Vehicle data status | `next_full_read`, `full_read_last_success`, `full_read_success_count`, `full_read_partial_count`, `full_read_failure_count` |
| Push connection | `reconnect_count` counts recoveries after the initial connection |

A valid Digital Twin check counts even if only some fields arrive or nothing changes. The full read can still show **Cached**. Full read counts include initial, scheduled, manual and alert-triggered reads. Skipped busy or cooldown slots do not count as failures.

The first load of 0.6.2 starts the configured full interval. Future restarts keep the deadline. If overdue, HA schedules one read shortly after startup and resumes the configured interval. A manual or charging-alert read leaves the scheduled deadline in place. Set the interval to zero to clear it.

The new behavior has offline fixture coverage. Live delivery and timing can vary by account and vehicle.

### Odometer fix in 0.6.1

After updating, restart Home Assistant and keep your existing entry. An EV refresh that completes before its matching Firebase response can now update **Odometer** directly. When GM sources disagree, the integration compares cumulative distances in kilometres and uses measurement times to break ties. The sensor keeps the winning reading’s metadata. This change applies to the current reading and restored data. It does not rewrite Recorder history or affect Trip A.

### Optional Digital Twin polling in 0.5.29

Under **Settings → Devices & services → Chevrolet On Demand → Configure**, turn on **Enable Digital Twin polling for EVs** to try this feature. It defaults to off. Existing full read and push options stay unchanged.

HA sends one combined GraphQL query for GM's cached data per poll. There are no follow-up field requests or vehicle refresh commands. Token renewal, full reads, push enrollment and charging alert reads can make separate requests. To minimize calls, leave full reads on demand or use 1440 minutes, and turn off **Read vehicle data after charging alerts** if you do not need those extra reads.

| Latest reported state | Default interval |
| --- | --- |
| Ignition on, used as a proxy for driving | 2 minutes |
| Charging with ignition off or unknown | 5 minutes |
| Parked or unknown | 15 minutes |

Only one interval runs at a time. Each accepts 1 to 1440 whole minutes. HA starts with a query shortly after enabling or restarting. A recent push with battery, range, ignition, charging and plug readings restarts the interval. A trip can begin and end between parked reads. GM can delay updates. There is no guaranteed safe request rate, and a second login may have different permissions or share service limits.

Newer measurements can update **Battery**, **Estimated range**, **Ignition**, **Charging state**, **Charge plug**, **Charge voltage**, **Odometer** (last completed trip) and **Last reported location**. Missing values keep the previous reading. No new entities are added. Capture can stay off. Use **Read vehicle data** for other fields such as tire pressure and command eligibility.

Inspect **Vehicle data status** for `digital_twin_status`, mode, interval, last attempt, next poll and the fields received and updated on the last attempt. A successful check can have zero changes. Individual readings show `source: digital_twin`, `reported_at`, `fetched_at` and `cached` when supplied by this query. Disabling polling stops future queries and keeps saved readings. HA skips busy slots and backs off after failures. If access is denied, the timer suspends until reload or disabling and re-enabling. Check account access before trying again.

### Check what GM advertises for your vehicle

After upgrading to 0.5.10, press **Read vehicle data** once. Open the vehicle's **Diagnostic → Vehicle details** and expand its attributes. This sensor uses the existing command eligibility read and works with payload capture off. **Refresh EV telemetry** only updates EV measurements.

- `supported_diagnostics` lists distinct diagnostic names from GM's command metadata. The sensor state is the count. If GM omits the list, the state is **Unknown** and other attributes can still be available.
- `vehicle_commands` shows command names, eligibility, reasons and available metadata. `features`, `permissions`, `rpo_codes` and `architecture` appear when supplied. HA omits account details, device IDs and command URLs from this sensor.
- Check `fetched_at` and `cached` after a restart. The sensor shares the controls snapshot and adds no scheduled requests.

For example, search the attributes for `VEH_SECURE_STATUS`. Even if it appears, an advertised capability alone cannot establish whether doors are locked or windows are closed.

### Update EV sensors from push

With push enabled, a successful `EV_COMMAND_RESPONSE` silent push can update the existing EV sensors and GPS tracker without another request. **Save notification payloads can stay off.** The integration checks the selected VIN, checks the EV session's vehicle ID when available, and requires one result with a valid charge percentage and measurement time. It ignores duplicate and older measurements. Old notifications are never replayed.

Look for `telemetry_result` on a new **Notification history** entry. `applied` means HA used the push, `duplicate` means it already had that measurement time, and `stale` means the reading was older. The regular HTTP reply may win the race. `refresh_triggered: false` means no extra API read was triggered. A sensor updated by push shows `source: push`. The EV telemetry details sensor also exposes supported extra metrics such as `bprecond` when supplied.

To test, leave push enabled, disable payload capture if desired and press **Refresh EV telemetry** once. Compare the new history entry and battery reading. GM may send data only in response to a request. This feature does not guarantee a continuous feed or provide door lock and window states.

### Update sensors from command status checks

Starting in 0.5.9, HA also checks the final HTTP status response for readings when a command needs the disconnected fallback. A successful or partially successful reply can carry EV metrics in `results`, location in `telemetry.data.position` or health readings in `diagnostics` or `commandResponse.body.diagnosticResponse`. The integration applies supported readings directly to existing sensors and the GPS tracker. It makes no extra vehicle request. **Save notification payloads can stay off.**

The request ID must match the pending command. A conflicting VIN or known EV vehicle ID disqualifies the response. HA checks measurement times when present. Undated results can update readings, but their age is unknown. A status-only response updates **Last remote command** and leaves readings alone. The status response formats have been tested with simulated data. Which fields GM includes for each vehicle and command remains unverified.

To inspect a final status response, enable **Save notification payloads**. Look for `source: status_poll` in **Notification history** and check the command name and `telemetry_result` when available. Push entries show `source: firebase`. Intermediate polls are skipped. When capture is off, status checks add no history entries. A status check never fires `chevy_push_received`.

### Check push and notification history

With push enabled, the integration registers its own receiver in the background after setup. No phone relay is needed. Open the vehicle's **Diagnostic** section.

- **Push connection** shows the Google connection. Check `registration`, `gm_device_listed` and `charging_alerts`. A connected receiver does not guarantee delivery. The message counter resets on reload.
- **Unreadable notifications** are skipped individually. Check `discarded_messages`, `last_discard_stage` and `last_discarded_at` on **Push connection**. Counts reset on reload. A skipped message cannot be recovered from HA history and does not trigger a vehicle read.
- **Notification history** counts up to 50 notifications. Its `notifications` attribute lists the newest first, including receipt time, alert type, vehicle match and read outcome. It survives normal restarts and reauthentication. Only new deliveries are recorded.
- Listen for `chevy_push_received` in **Developer Tools → Events**. Recognized labels include charging started, completed and interrupted. GM decides which messages are sent. Use these as hints and check the readings before acting.

### Firebase event details in 0.5.28

Leave **Save notification payloads** off and expand **Diagnostic → Notification history → notifications**. New Firebase entries show the following fields when GM supplies them. Older entries keep their original summaries.

| History field | GM field | Example |
| --- | --- | --- |
| `event_code` | `eventCode` | `EV_COMMAND_RESPONSE` or `SUBS_NOTFN` |
| `service_code` | `serviceCode` | `SILENT_PUSH` |
| `route_to` | `routeTo` | `Dashboard` or `TripHistoryDetails` |
| `message_type` | `type` | `lockDoor` |
| `notification_type` | `notificationType` | `charging.started` |

An unfamiliar value appears as `unknown`. Only recognized labels survive with capture off. Turning capture off clears saved payloads and keeps the labels across restarts. Anyone with access to the sensor may see the type and time of a trip or security alert.

To test, press **Refresh EV telemetry** once and look for a new `source: firebase` entry with `event_code: EV_COMMAND_RESPONSE`. After a normal drive, check for an additional entry such as `route_to: TripHistoryDetails`. Trip, theft, boundary, software update and other app labels have simulated coverage only. A message can still have `kind: other`. Check `vehicle_match` before interpreting it.

These labels describe incoming messages only. They add no subscriptions, notification preference edits, polling, command confirmations or changes to the `chevy_push_received` event. GM determines which alerts reach each receiver.

**Boundary alerts.** HA can recognize an incoming `BOUNDARY_ALERT` label. The myChevrolet app manages recipients separately for each saved boundary and vehicle. The observed app flow sends a shared list of devices and contacts. HA does not create boundaries or edit these lists. A boundary crossing alone does not establish ignition state.

### Automatic notification enrollment

**Upgrading to 0.5.24 from 0.5.21 through 0.5.23 with push enabled** runs a one-time, read-only review for receivers that finished enrollment with `verified` or `no_changes`. Keep the existing entry and restart HA after the update. The review reuses the receiver and sends no notification preference updates, including when an alert is off. It may open an ordinary GM One session to read EV settings. No vehicle refresh, new sensor, recurring polling or payload capture is required.

New installations still enroll automatically with push enabled. A direct upgrade from a successful 0.5.20 installation still reviews previously skipped categories and EV alert preferences for enrollment. Disable push before installing to skip this while push is off.

HA checks 13 activity and service categories. For an active, enabled category it can turn on an explicitly disabled contact only if GM uniquely identifies this HA installation. The app uses the selected VIN for Vehicle preferences and omits it for Customer preferences. A Customer alert can cover multiple vehicles on the account. HA targets one contact and leaves the shared category switch alone. No contact is created for a missing category. Shared trip onboarding, geofence creation, offers, news, location privacy and scheduled plug-in reminders are excluded.

Open **Diagnostic → GM notification preferences** on the vehicle.

| Attribute | How to read it |
| --- | --- |
| `read_only` | When true, this snapshot comes from the diagnostic review. `no_changes` and empty confirmation lists are expected, even if an individual lookup failed. |
| `categories` | Check `TRIP_INSIGHT_INDIV` and `TRIP_INSIGHT_MONTHLY` separately. HA also checks charging, EV, location, emergency, theft, camera, diagnostic, maintenance, proactive and data usage categories. |
| `scopes` and `ha_contact_enabled` | Verified scopes and GM's per-contact delivery flags. A true flag can be visible even when scope or permission to change it is unknown. |
| `catalog` | When a type is missing from the active list, HA requests the broader list once for diagnosis. `all` means the lookup succeeded. `active_only` or `unavailable` means only the initial listing is available. |
| `catalog_details` | For entries found only in the broader catalog, compare GM's reported `status`, `scope` and `category_enabled` with `ha_contact`, `ha_contact_enabled` and `unique_contact_id`. Missing or ambiguous fields cannot establish eligibility. |
| `catalog_details` → `other_app_contacts` | For individual trips and theft, `some_enabled` means another app destination has its delivery flag on. `all_disabled`, `unknown` and `none_listed` describe only the rows GM returned. None of these establish that switching on the shared category would leave phones untouched. |
| `ev_contact_checks` | For each known EV alert, `matched_by` shows which field matched HA. The field labels describe the kind of identifier without exposing it. When `contact_number` is `other_uuid`, look for both `matched_by: contact_value` and `number_matches_charging_id: true`. This means HA verified its installation and the separate charging contact ID together. |
| `ev_error` | If the EV check fails, look for the stage, reason and HTTP status when available. For example, `ev_session` indicates session setup and `contacts` indicates a response validation problem. |
| `ev_alerts` and `ev_status` | `checked` means HA read the device settings. `partial` keeps verified flags and marks individual problems as `unverified` or `ambiguous`. For an EV, GM One has separate device settings for charging started, completed, interrupted, discharging, Plug and Charge failure, public charging, general alerts, information, the plug-in reminder and news. Each row reports `enabled` or `disabled` when GM supplies a verified boolean flag. A missing or unrecognized flag stays `unknown`. `not_checked` or `unavailable` leaves the individual settings unconfirmed. |
| `confirmed` and `ev_confirmed` | Changes verified by a fresh read during this pass. Existing enabled contacts do not appear in these lists. |

**Verified** means HA confirmed the changes it made. Check individual rows for coverage. `inactive` and `outside_active_list` are skipped. `not_listed` means GM omitted the type from the available results. `no_ha_contact`, `category_disabled`, `category_unknown`, `scope_unverified` and `ambiguous` explain other skips. HA stops after an uncertain write or unexpected readback and does not replay it after restart. Check myChevrolet settings if you see `unverified`, `interrupted` or `other_contacts_changed`.

On the test Equinox EV, 0.5.23 found all ten EV settings. Each contact value matched HA's installation and each contact number matched HA's separate charging contact ID. The older check rejected that combination. Version 0.5.24 can read those flags using both matches. This change has offline coverage only. Individual trips and theft had their shared switches off and delivery flags on for HA and at least one other app destination. The review leaves those switches untouched.

Check that your phone still receives its usual alerts. GM decides what to send. After a trip, look in **Notification history** for a new Firebase entry. A saved preference cannot establish delivery, ignition events or continuous telemetry. Trip and location messages can be sensitive, especially with payload capture on.

### Inspect a notification payload

**Payload privacy.** With capture enabled, Firebase messages routed to a vehicle appear without field redaction. Single-vehicle accounts that have never switched vehicles also retain unknown and unmatched deliveries. With multi-vehicle routing, each history only receives new messages with a matching VIN. Anyone who can read the sensor may see VINs, URLs, request references, message IDs, GPS coordinates, private text or secrets in the delivery. Disable capture before upgrading if you do not want these details stored. Never post the history publicly.

**Save notification payloads** is off by default. For troubleshooting, open **Settings → Devices & services → Chevrolet On Demand → Configure**, enable payload capture, and submit. You can also choose this option during initial setup. Capturing a status response does not require a connected push receiver.

Open the vehicle's **Diagnostic → Notification history → Details** and expand `notifications`. The newest alert is first. Confirm `payload_capture_enabled` is true. Only new, successfully decoded notifications get a `payload` field. For example, a command response might contain the following illustrative data.

```json
{
  "priority": "high",
  "data": {
    "eventCode": "EV_COMMAND_RESPONSE",
    "serviceCode": "SILENT_PUSH",
    "vin": "EXAMPLE_VIN",
    "moreInfo": "true",
    "silentContent": {
      "ref": "example-request",
      "success": true,
      "results": [{"soc": 71, "cstate": "ACTIVE", "cplug": "connected"}]
    }
  }
}
```

For an EV command response, look under `payload.data.silentContent`. The integration decodes up to two layers of JSON. When `success` is true, the first result may include charge percentage (`soc`), charging state (`cstate`) and plug status (`cplug`). A failure may include an error code. GM may omit the command name or any of these readings.

The `moreInfo` flag does not trigger a lookup. Sensor updates and command confirmations use the incoming delivery independently of capture. Updating cannot recover previously redacted fields.

For `source: firebase`, inspect the original fields under `payload`, even for `kind: other`. A lock reply might include `data.eventCode`, `data.type`, `data.status`, `data.url`, `data.requestTime` and `data.completionTime`. Capture never opens the URL or changes how the integration confirms commands. A message larger than 32 KiB, nested beyond 32 levels or unsafe to serialize shows a truncation marker.

For `source: status_poll`, only matched final HTTP replies are saved. Their `results` remain unredacted up to 16 KiB. The surrounding 2 KiB of fields still use the HTTP privacy filter.

Payloads follow the same 50-entry limit and survive restarts. **Turn the setting off to erase saved payloads while keeping the summaries.** Pausing push alone keeps them. Previous backups or external copies may remain. This setting does not change polling, alert-triggered reads or the contents of `chevy_push_received`.

### Optional dashboard

For an optional dashboard, copy [equinox_alerts.yaml](dashboards/equinox_alerts.yaml) into `dashboards/`, replace the example sensor IDs throughout with your own and merge the following into `configuration.yaml`. Restart HA.

```yaml
lovelace:
  dashboards:
    equinox-alerts:
      mode: yaml
      title: Equinox alerts
      icon: mdi:bell-outline
      show_in_sidebar: true
      require_admin: true
      filename: dashboards/equinox_alerts.yaml
```

If registration fails, check outbound HTTPS and Google messaging connectivity on TCP 5228. Check the failed step on **Push connection**. After any rate limit expires, toggle push off and on to retry. A revoked Google registration may require manual recovery. Normal vehicle reads can work during a push outage.

### Remote controls

**GM command catalog** shows advertised commands. **Eligible Home Assistant controls** shows the implemented subset. Depending on eligibility, actions can include locks, climate, horn and lights, liftgate and charging controls. GM can still reject a request.

**Last remote command** first shows GM's immediate response. With push connected, a matching `SUBS_NOTFN` or `EV_COMMAND_RESPONSE` can resolve a pending request. **Save notification payloads can stay off.** A new command or reload clears the pending reference. A successful command does not establish current lock or window state.

Starting in 0.5.11, silent `SUBS_NOTFN` notifications can confirm door or trunk locks and unlocks, climate start and stop, horn and light controls, charging stop and charge limit changes. GM may send different formats or no push for some controls. HA checks the VIN, action, exact request ID and final status. It reads the request ID from the GM history URL locally and never opens that link.

To verify a response, check **Diagnostic → Notification history**. A recognized final reply for this vehicle shows `kind: command_response`, `command_status` and, when identifiable, `command`. A history entry can describe a command sent elsewhere. Only a match to HA's pending request changes **Last remote command**.

While **Push connection** is connected, HA makes no command status requests. If the receiver is disconnected or disabled and GM provided a trusted status link, HA checks the pending command every six seconds. Checks stop on reconnection, a final result or the original 90-second deadline. A disconnect does not restart the clock. Commands without a usable status link can remain unconfirmed. This fallback never resends a vehicle command. **Refresh EV telemetry** makes a single query and has no status link to poll.

### Mobile authorization and charging controls

**Charge limit** uses GM One `performSetChargingSettings`. The test Equinox accepted a target change with the earlier per-command authorization. Reusing the upgraded token across requests has only been tested with simulated replies.

**New in 0.5.30.** At sign-in and each automatic mobile token renewal, HA first obtains an ordinary GM token. When GM reports its permissions and they omit `priv`, HA requests `priv` once. This can add one exchange per mobile session, including the first session after a restart. There is no new timer or extra exchange per poll. HA uses one in-memory token for reads, push management and commands.

If GM refuses or omits `priv`, HA keeps the ordinary token. An upgrade must retain the same vehicles and every ordinary permission. Revocation still requires sign-in and GM cooldowns still apply. Charge-limit changes require a confirmed `priv` grant. Other eligible commands can use the ordinary token. HA never resends a command in response to a 403.

The test Equinox showed HTTP 403 on flash lights, unlock and climate start. The response did not identify the cause. Automatic negotiation has been tested with simulated responses. GM decides whether each command is allowed even when it grants `priv`.

After updating and restarting HA, press **Read vehicle data** once. Check **Diagnostic → GM command catalog**. Payload capture can stay off.

| Attribute | Meaning |
| --- | --- |
| `charge_limit_route` | `performSetChargingSettings` when the target is available. An empty value means HA has no eligible route. |
| `gm_priv_scope` | `present` if GM listed the exact `priv` scope in the mobile token exchange, `absent` if a readable list omitted it, or `unknown` if no usable list is available. |
| `gm_priv_request` | Latest automatic check. `granted` means the upgrade succeeded and `existing` means GM already included it. `denied`, `absent` or `unknown` mean a refusal, omission or unreadable upgrade. `incomplete`, `vehicle_mismatch`, `short_lived` and `failed` describe other unsuccessful upgrades. `ordinary_scope_unknown` skips the upgrade. `not_requested` means none has started. |
| `gm_scope_diagnostics` | Compare `ordinary` and `privileged` after the first read. Each section appears only when HA attempts that exchange. |
| `charge_limit_priv` | Last charge-limit authorization check. `not_requested` is normal before a target change. `existing` means the current token had the required grant. Other values indicate a failed check. |
| `ev_default_chrg` | `enabled`, `disabled` or `unknown` for the selected vehicle. An explicit denial blocks a target change. Missing data leaves the normal GM One eligibility checks in place. |
| `ev_session_source` | `header` when GM supplied a session header, `body` for a login-body token, or `invalid_header` if HA discarded an unusable update. |
| `ev_session_expiry` | `jwt` uses the token's expiry with a 30-second margin. `fallback` uses 30 minutes when no expiry is available. |
| `ev_session_expiry_format` | On a recognized JWT expiry, shows `seconds`, `milliseconds`, `seconds_string` or `milliseconds_string`. The label describes the last accepted expiry without exposing the token or its timestamp. |
| `ev_session_rotated` | True if the session header differed from the login body or a later response changed the token during this session. |

**Scope validation in 0.5.27.** HA still requests all five permissions for an upgrade. GM must return `priv` and every permission it actually granted to the current mobile token. On the test Equinox, GM omitted `msso` from both responses in 0.5.26. That combination now passes the local scope check. If GM grants `msso` on the ordinary token, the upgrade must preserve it too. HA keeps the current token and stops the change if it cannot read the ordinary grant or the upgrade loses a permission.

Both `missing` lists can show `msso` after a successful upgrade. You can verify authorization without sending a command. Check the active scope and request outcome together.

| Field in each exchange | Meaning |
| --- | --- |
| `requested` | The ordinary request includes `onstar`, `gmoc`, `user` and `msso`. The upgrade adds `priv`. |
| `returned` | Known permissions listed in GM's response `scope`. |
| `missing` | Requested names absent from that response. This list alone cannot tell you whether the upgrade succeeded. An empty list means all requested names appeared. A null value means HA could not compare them. |
| `jwt_scope` and `jwt_scp` | Known names from each access token claim, displayed separately. These claims are unverified and cannot grant permission. |

Only those five names can appear. A missing or unreadable source shows `null`. A new ordinary exchange starts a fresh comparison. Reusing an existing grant makes no extra request. The comparison clears on integration reload or restart.

Look for `gm_priv_scope` set to `present` and `gm_priv_request` set to `granted` or `existing`. The catalog describes the mobile session at its last update. `charge_limit_priv` is historical and may differ after renewal.

If the upgrade loses a required permission or changes vehicle access, HA keeps the ordinary token and stops charge-limit changes. A token change requires a fresh GM One session on the next EV operation. HA does not collect a PIN or change GM verification requirements.

The `ev_session_*` fields describe the last EV session observed since setup. They can remain visible after a rejection. They do not prove the session is still valid. HA requests a fresh session only when needed by a vehicle operation. No extra timer or login is required.

If **Read vehicle data status** is **Partial**, check its `detail` attribute and **Vehicle data status** → `cached_sources`. If charging is cached, the displayed target and battery level may be old. A connected push receiver does not confirm that the EV session opened.

Version 0.5.17 accepts EV session expiry times in Unix seconds or milliseconds, including decimal strings. If opening the EV session fails, HA stops before sending the target. Use a single **Read vehicle data** to diagnose session setup and wait for fresh charging data before testing a target change.

After a successful read, try a single supported target change and check **Last remote command**. If GM denies the request, stop. A 403 alone gives no further reason. Share only the diagnostic labels above and the error code. Keep full payloads, identifiers and tokens private.

- **Charge limit** sets the battery target percentage. Use a value your car offers, such as 80, 90 or 100. Check which charging location profile the vehicle is using. The number displays the last measured target. Charging power is a separate setting.
- **Charge now** requests a one-time override. Test when plugged in, below the target and waiting for a schedule. The button sends no schedule or charging mode changes. A delayed mode can remain selected during active charging.

Try one control at a time. **Last remote command** shows GM's result. Its `verification` attribute compares fresh readings with the requested target or active charging state for up to four minutes. **Observed** means the vehicle reported the desired value during that window. This can also happen if the vehicle was already in that state. **Different reading** can change as newer telemetry arrives. **Unconfirmed** means HA could not verify the change. Check the vehicle before trying again.

Immediate dated EV readings, push and status replies can update sensors with payload capture off. HA allows up to four minutes for a matching EV control reply. The disconnected polling limit remains 90 seconds. No automatic follow-up refresh is added. Use **Refresh EV telemetry** for an explicit measurement if needed.

<!-- ha-marketplace:exclude-start -->
## Development

The fixture suite runs without a vehicle, GM login or live push receiver. It was tested with Python 3.14 and Home Assistant Core 2026.10.4. Run these commands in a fresh virtual environment from the repository root.

```sh
python -m pip install -r requirements-test.txt
python -m pytest --asyncio-mode=auto -q ha_tests
```

Start with the [change checklist for contributors and coding agents](AGENTS.md). The [architecture guide](ARCHITECTURE.md) maps each module and traces a reading from GM to a Home Assistant entity. The [decision record](DECISIONS.md) explains command confirmation, disconnected polling, measurement timing and payload privacy.

### Publishing an update

Change `version` in `custom_components/chevy_on_demand/manifest.json`, run the tests and check the validation workflow. Publish a GitHub release with the exact same version as the tag, for example `0.5.3`. Include any upgrade instructions in the release notes. Marketplace and HACS read the integration folder from the release source, so no ZIP asset is required.
<!-- ha-marketplace:exclude-end -->

## License and attribution

The original code and documentation are available under the [MIT License](LICENSE). The Chevrolet name, logos and other third-party trademarks and artwork belong to their respective owners and are excluded from this grant. This project is unofficial.

Browser authentication adapts [hass-mychevrolet](https://github.com/babgvant/hass-mychevrolet) under its [MIT license](custom_components/chevy_on_demand/LICENSE). [OnStarJS](https://github.com/BigThunderSR/OnStarJS) provided a reference for vehicle requests.
