# HASSL v0.7.1

HASSL v0.7.1 is a patch release that fixes an off/on race in light sync groups.

## Sync fixes

- Light attribute changes emitted during an off transition are ignored so they cannot be republished through `light.turn_on`.
- Changing the sync proxy to off cancels any in-flight brightness and color writers before propagating the off command.
- Attribute writers verify the group is still on both when they start and immediately before calling `light.turn_on`.
- Recovery and startup reconciliation do not apply turn-on-style light attributes when the saved sync state is off.
- The behavior is integration-independent and applies equally to Matter, vendor, and other Home Assistant light entities.

## Inspection commands

- `hasslc validate` checks source, imports, names, and resolved sync properties without generating YAML.
- `hasslc explain` reports resolved aliases, sync capabilities and recovery behavior, rules, and schedules.
- Both commands support JSON output for tooling.

## Verification

- Added regression coverage for off-transition attribute events and in-flight writer cancellation.
- All 66 tests pass.
