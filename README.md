# ha-myChevy

**Chevrolet On Demand** is an experimental Home Assistant integration built for personal use. It has been tested on **one vehicle only, a 2025 Chevrolet Equinox EV**. It is an unofficial project with no affiliation with General Motors, Chevrolet or OnStar.

The integration reads vehicle data from GM, can listen for push notifications and offers remote controls when GM reports that they are eligible. It uses undocumented services that may change or stop working. Each GM account can have one selected vehicle.

> **Before installing**
>
> Some controls can unlock a real vehicle, start climate control or change charging. Restrict access to Home Assistant and review the [security and privacy notes](SECURITY.md). Use the vehicle or official app to verify anything important.

## What has been tested

| Feature | Evidence and limitations |
| --- | --- |
| Battery level, estimated range and charging state | A manual read returned these values on the test Equinox EV. GM's stored data can be stale. |
| Direct push | A registered receiver connected to Google, appeared in GM preferences and reconnected after a reload. Actual delivery of a charging alert and simultaneous delivery to a phone are still unverified. |
| Other readings | Plug status, charge limit, ignition, tire pressure, odometer, location and diagnostics depend on the vehicle and the response from GM. |
| Doors and windows | Lock and unlock are commands. This integration has no verified sensor for current door lock or window position. A completed command does not establish the current state. |
| Other vehicles and accounts | Untested. A different model, region, subscription or account may behave differently. |

## Install

1. Download and extract this repository. Copy only the `custom_components/chevy_on_demand` directory into the `custom_components` folder beside your Home Assistant `configuration.yaml`. Confirm that `custom_components/chevy_on_demand/manifest.json` exists.
2. Restart Home Assistant. Go to **Settings → Devices & services → Add integration → Chevrolet On Demand**.
3. Open the GM sign-in link in a desktop browser. Open the browser's Network panel and enable **Preserve log** before signing in. Complete the login and MFA on GM's site.
4. Find the redirect beginning with `msauth.com.gm.mychevrolet://auth` in the request list or the final redirect's Location header. Copy the complete URL from this attempt into Home Assistant's **Authorization callback** field. The browser may say it cannot open the app. Keep the callback private, clear the clipboard and close the Network panel. Never share a network export.
5. Select the vehicle, display units and data preferences. **Push is enabled by default for a new setup.** Uncheck it before submitting if you do not want another receiver registered with GM. Leave **Polling interval** at `0` for on-demand reads.

For upgrades, replace the integration directory and restart HA. Keep the existing config entry to preserve its device ID and alert history. Change options under **Settings → Devices & services → Chevrolet On Demand → Configure**. Older entries may need push enabled manually. Disable the old standalone Chevrolet Push listener before using this integration.

## When data changes

- **First setup** reads the vehicle once. After a restart, HA restores the last saved readings. Check **Vehicle data status** and the time of the reading.
- **Read vehicle data** fetches GM's stored readings, health and command eligibility. **Refresh EV telemetry** explicitly requests a newer EV snapshot from the vehicle. Health and eligibility keep their previous values until the next normal read.
- **Polling interval** in whole minutes controls scheduled reads. Zero disables the schedule. Setup, manual actions, push registration, alert-triggered reads and command status checks can still use the network. Frequent reads may trigger rate limits.
- **Read vehicle data after charging alerts** requests stored readings at most once a minute when a charging hint contains one matching VIN. Alerts without a matching vehicle are skipped. A push by itself cannot set an accurate charge percentage.

### Check push and notification history

With push enabled, the integration registers its own receiver in the background after setup. No phone relay is needed. Open the vehicle's **Diagnostic** section.

- **Push connection** shows the Google connection. Check `registration`, `gm_device_listed` and `charging_alerts`. A connected receiver does not guarantee delivery. The message counter resets on reload.
- **Notification history** counts up to 50 notifications. Its `notifications` attribute lists the newest first, including receipt time, alert type, vehicle match and read outcome. It survives normal restarts and reauthentication. Only new deliveries are recorded.
- Listen for `chevy_push_received` in **Developer Tools → Events**. Recognized labels include charging started, completed and interrupted. GM decides which messages are sent. Use these as hints and check the readings before acting.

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

**GM command catalog** shows advertised commands. **Eligible Home Assistant controls** shows the implemented subset. Depending on eligibility, actions can include locks, climate, horn and lights, liftgate and charging controls. GM can still reject a request. **Last remote command** shows the result. For pending commands with supported status links, HA checks every six seconds for up to 90 seconds. An unavailable result leaves completion unknown.

## Development

The fixture suite runs without a vehicle, GM login or live push receiver. It was tested with Python 3.14 and Home Assistant Core 2026.10.4. Run these commands in a fresh virtual environment from the repository root.

```sh
python -m pip install -r requirements-test.txt
python -m pytest --asyncio-mode=auto -q ha_tests
```

The integration separates browser sign-in (`gm_auth/`), GM requests and vehicle data (`http.py`, `vehicle.py`, `telemetry.py`), private persistence (`storage.py`, `snapshot.py`), Google enrollment (`google_receiver.py`), GM notification registration (`push_api.py`), listener lifecycle (`push.py`) and notification handling (`notifications.py`, `notification_history.py`). The platform modules expose entities.

Browser authentication adapts [hass-mychevrolet](https://github.com/babgvant/hass-mychevrolet) under its [MIT license](custom_components/chevy_on_demand/LICENSE). [OnStarJS](https://github.com/BigThunderSR/OnStarJS) provided a reference for vehicle requests.
