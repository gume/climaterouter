# ClimateRouter integration package

Home Assistant custom integration that presents one virtual `climate` entity and routes it between a radiator
thermostat (VTherm `over_switch`) and an AC thermostat (VTherm `over_climate`).

Implemented milestones (see [`docs/PLAN.md`](../../docs/PLAN.md)):

- **M1** — config/options/reconfigure flow, device, proxy entity, services, diagnostics, translations, tests.
- **M2** — pure routing with outdoor hysteresis, route override, `off`/`cool`, command forwarding,
  state mirroring, status sensors and override/route buttons.
- **M3** — handover state machine: idle detection, off confirmation, timeout, pending command carriage, startup
  reconciliation, handover events and the handover-pending binary sensor.
- **M4** — bounded manual override: temperature/preset/mode service, baseline capture/restore, absolute deadline,
  persistence, handover forwarding, override events, override binary sensor, remaining sensor and cancel button.
- **M5** — conflict detection: own-context suppression, guard classification, setpoint/preset/mode mismatch,
  inactive/both-on targets, unavailable targets, underlying timed presets, monitor/reassert/adopt policies,
  auto-resolve switches, conflict events/history, attributes and the clear button.
- **M6** — feature-flagged boost: bounded both-target operation with heat-only and availability interlocks,
  persistence, boost events, active/remaining entities, and a safe handover back to single-target routing.

## Lovelace cards

The proxy exposes a read-only subset of the active target's VTherm attributes (`vt_display.py`), so Equinox and
similar cards can show the regulation percentage of the active target. VTherm identity-detection attributes
(`is_*_configured` and `specific_states`) are only exposed when the `expose_vtherm_identity` option is enabled,
because they make cards render controls the proxy cannot operate. The lock is deliberately not exposed: Equinox
calls `versatile_thermostat.lock`/`unlock` on the card entity, which a proxy cannot receive. Set
`hide_lock_button: true` when the card targets the proxy.

## Entities

| Entity | Purpose |
|---|---|
| `climate.<name>` | Proxy thermostat used by Scheduler and the UI. Its `self_stopped` attribute lists targets that stopped themselves, with the VTherm reason (`auto_start_stop`, `window`, `inhibit`, `safety`, `off`) and since when. |
| `sensor.<name>_active_target` | `radiator`, `ac`, `both` or `none`. |
| `sensor.<name>_pending_target` | Target waiting for the old one to become idle. |
| `sensor.<name>_route_reason` | Why the current route was chosen. |
| `binary_sensor.<name>_handover_pending` | A route change is waiting for an idle target. |
| `binary_sensor.<name>_manual_mode` | Proxy-owned manual mode is active. |
| `sensor.<name>_manual_remaining` | Whole minutes left in manual mode (unknown when the timer is off). |
| `sensor.<name>_manual_until` | Absolute manual-mode deadline. |
| `sensor.<name>_manual_timer_minutes` | Selected timer length (diagnostic). |
| `switch.<name>_manual_mode` | Enter manual mode / return to the schedule. |
| `select.<name>_manual_timer` | Choose a timer length or `off`; always available and shows `off` (crossed-out timer icon) when unused. |
| `binary_sensor.<name>_boost_active` | Both targets are active during a bounded boost. |
| `binary_sensor.<name>_conflict_check` | An underlying VTherm differs from the expected state. |
| `sensor.<name>_conflict_detail` | Human-readable summary of the active conflicts; attributes contain the full conflict list. |
| `sensor.<name>_conflict_count` | Total conflicts detected since startup. |
| `sensor.<name>_target_mismatch_detail` | Why the radiator and AC differ from each other (setpoint/preset, plus off/unavailable state), with both values as attributes. |
| `binary_sensor.<name>_targets_agree` | The radiator and AC setpoints or presets differ (diagnostic). |
| `sensor.<name>_boost_remaining` | Whole minutes left in boost. |
| `select.<name>_route_override` | Force `auto`, `radiator` or `ac`. |
| `button.<name>_recalculate_route` | Re-evaluate immediately. |
| `button.<name>_return_to_schedule` | End manual mode and restore the schedule. |
| `button.<name>_clear_conflicts` | Acknowledge and clear current conflicts. |
| `button.<name>_force_handover` | Finish a pending handover without waiting for the old target to idle. |
| `lock.<name>_lock` | Optional accidental-touch UI lock (user commands only). |
| `binary_sensor.<name>_outdoor_sensor_check` | Outdoor temperature is missing, unusable or stale (diagnostic). |
| `sensor.<name>_outdoor_temperature` | Outdoor value the router used. |

When the selected target stops itself (VTherm auto start/stop, window detection, inhibition while the DHW
charges, safety), the router keeps the route and the active target, writes no mode to that target, and the proxy
stays on with `hvac_action: off`. Setpoint and preset changes are still written, so the target resumes with the
right values, and the target is picked up again as soon as it reports itself back. A mode command, a user move,
manual mode, boost or `turn_on` reasserts the mode once; a scheduler setpoint or preset does not. A restart keeps
the hold instead of starting the target again. An inactive target that wakes up is reported as
`both_targets_on` without interrupting the active target, and is switched off once idle when
`auto_resolve_simultaneous` is enabled.

A problem sensor reads `OK` while it is off, so the health checks are named after the check they perform and
not after the fault they report (`Outdoor sensor check: OK`, not `Outdoor sensor stale: OK`). The device
classes and the unique ids are unchanged, so an installed entry keeps the entity ids it already registered and
only sees the new friendly names.

## Services

- `climaterouter.recalculate`
- `climaterouter.set_route_override` (`route: auto|radiator|ac`)
- `climaterouter.clear_route_override`
- `climaterouter.enter_manual_mode` (`temperature`, `preset_mode`, or `hvac_mode` + optional `duration_minutes`)
- `climaterouter.set_manual_timer` (`minutes`; `0` or omitted switches the timer off)
- `climaterouter.return_to_schedule`
- `climaterouter.set_manual_override` / `cancel_manual_override` (deprecated aliases)
- `climaterouter.set_boost` (`duration_minutes`, `targets: both`; requires `boost_enabled` and heat mode)
- `climaterouter.cancel_boost`
- `climaterouter.clear_conflicts`
- `climaterouter.force_handover`
- `climaterouter.lock` / `climaterouter.unlock` (optional `code`; UI lock only)

All services target the proxy climate entity.

## Development

```bash
python -m venv .venv
.venv/bin/pip install -r requirements_test.txt
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/pytest
```

The unit tests cover the pure routing/domain layer and do not need a Home Assistant runtime.
