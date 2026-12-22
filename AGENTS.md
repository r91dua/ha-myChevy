# Working on Chevrolet On Demand

These instructions apply to the whole repository. Before editing, read [the architecture](ARCHITECTURE.md) and [the decisions](DECISIONS.md) for the area you are changing. Check [SECURITY.md](SECURITY.md) before touching authentication, storage, logs or diagnostics.

## Preserve these behaviors

- Use push first. Check a trusted pending command URL only while push is disconnected, every six seconds within the original 90 seconds. Recheck connectivity after waiting. EV controls may still receive push for up to 240 seconds from submission. Never resend a command to discover its status. EV refresh is a single query.
- Treat command confirmation and sensor measurements separately. Require an exact live request reference for confirmation. Never infer lock or window state from a successful command.
- Apply validated push and final status readings with payload capture both off and on. Keep partial updates local to the supplied fields. Protect newer measurements and GPS fixes from late replies.
- Reuse the controls snapshot for Vehicle details. Keep personal account fields out. Preserve full Firebase history only when capture is enabled, keep HTTP status filtering separate and test both formats across reload and opt-out.
- Keep scheduled reads, optional charging alert reads and explicit vehicle refreshes separate. Respect GM cooldowns. Avoid extra requests, vehicle wakeups and silent changes to defaults.
- Preserve the integration domain, entity unique IDs, units, event schema and stored data. Include a migration and regression test for incompatible changes.

## Keep the code maintainable

- Keep transport, parsing, coordination, persistence and entity presentation in their own modules. Prefer small functions with descriptive names. Comment the reason for race handling, validation and privacy decisions where it matters.
- Use synthetic fixtures. Never commit personal identifiers, coordinates, credentials, receiver keys, real deliveries, APKs or Home Assistant storage. Keep authentication material out of logs, entity attributes and events.
- Update the decision record when a rule changes, the architecture when responsibilities move, and the README for user-visible changes. Distinguish simulated coverage from observations on the single test vehicle.

## Verify and publish

- Run the [offline test suite](README.md#development) from the repo root. Add regression coverage for changed behavior. Check capture off and on, disconnect and reconnect, stale or foreign data and reloads where relevant.
- Review the staged diff for private information and run `git diff --cached --check`. Report what was tested and any remaining uncertainty.
- Keep live vehicle tests, production deployments, pushes and releases within the user's request. A push to main is separate from a release. For a requested release, follow [Publishing an update](README.md#publishing-an-update).
