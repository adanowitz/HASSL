HASSL v0.7.0

Highlights
- Sync propagation now respects the live capabilities reported by Home Assistant instead of assuming every entity in a domain supports every attribute.
- Brightness-only lights participate in shared power and brightness synchronization without receiving unsupported color-temperature or color commands.
- Sync groups reconcile their restored proxy state after Home Assistant restarts, including devices whose startup recovery transition occurred before automations were ready.
- Holiday schedule windows support month, recurring date, and absolute date ranges.

Runtime sync capabilities
- Light capabilities are derived from `supported_color_modes` only when a relevant event-driven automation runs; no polling is added.
- `sync shared` propagates an attribute only when every member currently reports support for it.
- `sync all` guards each member separately so an attribute is sent only to capable targets.
- Upstream, downstream, recovery, and writer-script paths all enforce capability checks.
- Unavailable targets are skipped before context stamping or service calls.
- Missing capability data suspends the affected attribute path and is re-evaluated on later events rather than being cached as permanently unsupported.
- Color-capable lights continue to track the active color mode so HS/RGB and color-temperature updates do not fight each other.

Recovery and restart safety
- A member returning from `unknown` or `unavailable` receives the current proxy values instead of publishing its cached device state upstream.
- Attribute values are restored before on/off state, and invalid or unrestored proxy values are not written.
- Generated startup reconciliation reapplies restored proxies to every currently available sync member after Home Assistant starts.
- Devices still unavailable at startup continue to use the normal reconnect recovery path later.
- Entity-wide and property-specific context stamps prevent recovery writes from feeding back into other sync properties.

Holiday schedule periods
- Schedule windows can be scoped with `during months`, including wraparound month ranges.
- Recurring `MM-DD` ranges and absolute `YYYY-MM-DD` ranges are supported.
- Period constraints compose with weekday, weekend, daily, and holiday modifiers.

Validation
- Added regression coverage for brightness-only and color-capable light groups, group-wide shared capability gating, guarded `sync all` targets, unavailable recovery, inversion, context-loop prevention, and Home Assistant startup reconciliation.
- The complete test suite passes with 61 tests.
- The whole-home test configuration rebuilds to 69 YAML files, and all generated Jinja templates parse successfully.

Compatibility
- Package version is now 0.7.0.
- Python 3.11 or newer remains required.
- Existing HASSL source syntax remains supported; capability safety is implemented in generated Home Assistant automations.
