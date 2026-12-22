# Decisions behind vehicle updates

This experimental integration has been tried on one 2025 Chevrolet Equinox EV. A successful EV refresh produced a silent push with telemetry. Unsolicited alerts, delivery alongside a phone and behavior on other vehicles remain unverified. The disconnected status payload formats are covered by simulated responses. See the [architecture](ARCHITECTURE.md) for implementation paths.

## Separate a command outcome from a measurement

A matching `EV_COMMAND_RESPONSE` with `SILENT_PUSH` carries a `silentContent` object, sometimes JSON encoded. Decode at most two layers. Require a matching vehicle, an explicit boolean outcome and an exact pending reference to resolve a control. An early reply can precede the POST receipt, so temporarily keep a bounded set of outcomes and match when the ID is known. A new command replaces the previous pending reference.

A successful lock request describes what GM reported about a command. Current lock and window positions require independent measurements. Likewise, valid EV measurements can update sensors even when no command is pending. A successful EV refresh acknowledgement without readings is insufficient to complete that read via push.

## Prefer push and bound the fallback

The integration avoids redundant requests and vehicle wakeups. A connected receiver suppresses command status checks, even if an individual push is missed. While disconnected or disabled, a pending control with a trusted status link can issue a GET every six seconds until its original 90-second deadline. Reconnecting pauses checks. Disconnecting again uses the time remaining. A timeout means completion is unknown. Never repeat the control request.

EV refresh has no status link. The `moreInfo` flag alone triggers no lookup. A zero scheduled interval disables timed reads. The optional stored read after a matching charging hint has a separate switch and one-minute limit.

## Use the measurement clock

Push and HTTP responses may arrive out of order. For direct EV push, require one unambiguous result with a vehicle ID, a plausible timestamp and valid state of charge. Ignore duplicate or stale measurements. Protect a newer GPS fix even if other fields are newer in the incoming record.

A matched final status response can contain only a subset of readings. Accept recognized fields with valid units and values. Undated status fields may update values while retaining prior measurement clocks. Their age is unknown. A missing field must not erase an unrelated reading. Reject conflicting vehicle identities and avoid changing readings on failed commands.

## Keep capture separate from processing

Use the original delivery or matched status body for validation. Never use history as the source of sensor updates. A malformed message should be counted and skipped without dropping the receiver. The HA push event contains metadata only. Status checks do not emit push events.

History retains up to 50 entries across restarts. Capture defaults off. Enabling it stores bounded, unredacted `results` for all notification types, including possible locations and identifiers, with filters around the rest of the payload. Only capture-enabled history includes matched final status responses. Turning capture off clears saved payloads and retains summaries. The separate vehicle snapshot can still include GPS. See [Security and privacy](SECURITY.md) before changing these boundaries.
