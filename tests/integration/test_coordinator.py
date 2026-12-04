"""Integration tests for coordinator routing and manual mode."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_mock_service,
)

from custom_components.climaterouter.const import (
    CONFLICT_CLEAR_AFTER,
    CONFLICT_REASSERT_GRACE,
    DOMAIN,
    EVENT_BOOST_ENDED,
    EVENT_CONFLICT_CLEARED,
    EVENT_CONFLICT_DETECTED,
    EVENT_HANDOVER_ABORTED,
    EVENT_HANDOVER_STARTED,
    EVENT_MANUAL_MODE_ENDED,
)
from custom_components.climaterouter.models import (
    HVAC_COOL,
    HVAC_HEAT,
    HVAC_OFF,
    PRESET_OFF,
    READ_ONLY_HARD,
    READ_ONLY_OFF,
    READ_ONLY_SOFT,
    ROUTE_AC,
    Target,
)

RADIATOR = "climate.radiator"
AC = "climate.ac"
OUTDOOR = "sensor.outdoor"

USER = Context(user_id="user-1")


def _entry_data(**overrides: Any) -> dict[str, Any]:
    """Return entry data tuned for fast, deterministic routing."""
    data: dict[str, Any] = {
        "name": "Test Router",
        "radiator_entity_id": RADIATOR,
        "ac_entity_id": AC,
        "outdoor_sensor_entity_id": OUTDOOR,
        "startup_grace": 0,
        "settle_time": 0,
        "min_route_dwell": 0,
        "handover_idle_confirm": 0,
        "off_confirm_timeout": 1,
    }
    data.update(overrides)
    return data


def _set_entities(hass, *, outdoor: float = 5.0) -> None:
    hass.states.async_set(
        RADIATOR,
        STATE_OFF,
        {"hvac_modes": [HVAC_HEAT], "min_temp": 7, "max_temp": 35},
    )
    hass.states.async_set(
        AC,
        STATE_OFF,
        {"hvac_modes": [HVAC_HEAT, "cool"], "min_temp": 16, "max_temp": 30},
    )
    hass.states.async_set(OUTDOOR, str(outdoor), {"unit_of_measurement": "°C"})


async def _setup(hass, *, outdoor: float = 5.0, **data: Any):
    """Set up one entry and return it with its coordinator."""
    _set_entities(hass, outdoor=outdoor)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Test Router",
        data=_entry_data(**data),
        unique_id="test-router",
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry, entry.runtime_data


async def test_routes_to_radiator_when_cold(hass) -> None:
    """A fresh heat command below the cold threshold starts the radiator."""
    _entry, coordinator = await _setup(hass, outdoor=5.0)

    await coordinator.async_set_temperature(temperature=21, hvac_mode=HVAC_HEAT)
    await hass.async_block_till_done()

    assert coordinator.data.ready is True
    assert coordinator.data.active_targets == frozenset({Target.RADIATOR})
    assert coordinator.data.route_reason == "outdoor_cold"
    assert coordinator.data.desired.target_temperature == 21


async def test_switches_to_ac_when_outdoors_get_mild(hass) -> None:
    """The route follows outdoor hysteresis once the radiator is idle."""
    _entry, coordinator = await _setup(hass, outdoor=5.0)
    await coordinator.async_set_temperature(temperature=21, hvac_mode=HVAC_HEAT)
    await hass.async_block_till_done()

    hass.states.async_set(OUTDOOR, "15.0", {"unit_of_measurement": "°C"})
    await coordinator.async_recalculate()
    await hass.async_block_till_done()

    assert coordinator.data.active_targets == frozenset({Target.AC})
    assert coordinator.data.route_reason == "hysteresis"


async def test_route_override_wins_over_outdoor_temperature(hass) -> None:
    """An explicit route override bypasses the hysteresis decision."""
    _entry, coordinator = await _setup(hass, outdoor=5.0)
    await coordinator.async_set_temperature(temperature=21, hvac_mode=HVAC_HEAT)
    await hass.async_block_till_done()

    await coordinator.async_set_route_override(ROUTE_AC)
    await hass.async_block_till_done()

    assert coordinator.data.route_override == ROUTE_AC
    assert coordinator.data.active_targets == frozenset({Target.AC})
    assert coordinator.data.route_reason == "manual_route"


async def test_user_setpoint_starts_and_ends_manual_mode(hass) -> None:
    """A user setpoint move starts manual mode without changing the baseline."""
    _entry, coordinator = await _setup(hass, outdoor=5.0)
    await coordinator.async_set_temperature(temperature=20, hvac_mode=HVAC_HEAT)
    await hass.async_block_till_done()
    assert coordinator.data.manual_mode is None

    await coordinator.async_set_temperature(temperature=23, context=USER)
    await hass.async_block_till_done()

    manual = coordinator.data.manual_mode
    assert manual is not None
    assert manual.desired.target_temperature == 23
    assert manual.desired.hvac_mode == HVAC_HEAT
    assert coordinator.data.desired.target_temperature == 23

    await coordinator.async_return_to_schedule()
    await hass.async_block_till_done()

    assert coordinator.data.manual_mode is None
    assert coordinator.data.desired.target_temperature == 20


async def test_turn_off_ends_manual_mode(hass) -> None:
    """An explicit off is a safety command and clears manual mode."""
    _entry, coordinator = await _setup(hass, outdoor=5.0)
    await coordinator.async_set_temperature(temperature=20, hvac_mode=HVAC_HEAT)
    await coordinator.async_set_temperature(temperature=23, context=USER)
    assert coordinator.data.manual_mode is not None

    await coordinator.async_turn_off(context=USER)
    await hass.async_block_till_done()

    assert coordinator.data.manual_mode is None
    assert coordinator.data.desired.hvac_mode == "off"
    assert coordinator.data.active_targets == frozenset()


async def test_user_turn_on_starts_manual_mode(hass) -> None:
    """Turning the proxy on from the UI starts manual mode."""
    _entry, coordinator = await _setup(hass, outdoor=5.0)
    await coordinator.async_set_temperature(temperature=20, hvac_mode=HVAC_HEAT)
    await coordinator.async_turn_off()
    await hass.async_block_till_done()
    assert coordinator.data.desired.hvac_mode == HVAC_OFF
    assert coordinator.data.manual_mode is None

    await coordinator.async_turn_on(context=USER)
    await hass.async_block_till_done()

    manual = coordinator.data.manual_mode
    assert manual is not None
    assert manual.desired.hvac_mode == HVAC_HEAT
    assert coordinator.data.desired.hvac_mode == HVAC_HEAT


async def test_user_hvac_mode_change_starts_manual_mode(hass) -> None:
    """A user heat/cool change starts manual mode, like a setpoint change."""
    _entry, coordinator = await _setup(hass, outdoor=5.0)
    await coordinator.async_set_temperature(temperature=20, hvac_mode=HVAC_HEAT)
    await hass.async_block_till_done()
    assert coordinator.data.manual_mode is None

    await coordinator.async_set_hvac_mode(HVAC_COOL, context=USER)
    await hass.async_block_till_done()

    manual = coordinator.data.manual_mode
    assert manual is not None
    assert manual.desired.hvac_mode == HVAC_COOL


async def test_direct_user_vtherm_move_starts_manual_mode(hass) -> None:
    """A direct VTherm move by the user starts manual mode."""
    _entry, coordinator = await _setup(hass, outdoor=5.0)
    await coordinator.async_set_temperature(temperature=20, hvac_mode=HVAC_HEAT)
    await hass.async_block_till_done()
    assert coordinator.data.manual_mode is None
    assert coordinator.data.active_targets == frozenset({Target.RADIATOR})

    hass.states.async_set(
        RADIATOR,
        HVAC_HEAT,
        {
            "hvac_modes": [HVAC_HEAT],
            "hvac_action": "heating",
            "temperature": 23,
            "min_temp": 7,
            "max_temp": 35,
        },
        context=USER,
    )
    await hass.async_block_till_done()

    manual = coordinator.data.manual_mode
    assert manual is not None
    assert manual.desired.hvac_mode == HVAC_HEAT
    assert manual.desired.target_temperature == 23


async def test_falls_back_to_ac_when_radiator_unavailable(hass) -> None:
    """A cold route falls back to a capable target when the first one is gone."""
    _entry, coordinator = await _setup(hass, outdoor=5.0)
    hass.states.async_set(RADIATOR, "unavailable")

    await coordinator.async_set_temperature(temperature=21, hvac_mode=HVAC_HEAT)
    await hass.async_block_till_done()

    assert coordinator.data.active_targets == frozenset({Target.AC})
    assert coordinator.data.route_reason == "fallback_unavailable"


async def test_stale_outdoor_holds_current_target(hass) -> None:
    """A missing outdoor reading keeps the current target instead of flapping."""
    _entry, coordinator = await _setup(hass, outdoor=5.0)
    await coordinator.async_set_temperature(temperature=21, hvac_mode=HVAC_HEAT)
    await hass.async_block_till_done()

    hass.states.async_set(OUTDOOR, "unknown")
    await coordinator.async_recalculate()
    await hass.async_block_till_done()

    assert coordinator.data.active_targets == frozenset({Target.RADIATOR})
    assert coordinator.data.route_reason == "fallback_outdoor"


async def test_startup_adopts_a_running_target(hass) -> None:
    """A target that is already heating is adopted without a command."""
    hass.states.async_set(
        RADIATOR,
        HVAC_HEAT,
        {
            "hvac_modes": [HVAC_HEAT],
            "hvac_action": "heating",
            "temperature": 19,
            "min_temp": 7,
            "max_temp": 35,
        },
    )
    hass.states.async_set(AC, STATE_OFF, {"hvac_modes": [HVAC_HEAT, "cool"]})
    hass.states.async_set(OUTDOOR, "5.0", {"unit_of_measurement": "°C"})

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Test Router",
        data=_entry_data(),
        unique_id="test-router",
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator = entry.runtime_data
    assert coordinator.data.active_targets == frozenset({Target.RADIATOR})
    assert coordinator.data.desired.hvac_mode == HVAC_HEAT
    assert coordinator.data.desired.target_temperature == 19


async def test_desired_state_survives_reload(hass) -> None:
    """The persisted desired state is restored when the entry reloads."""
    entry, coordinator = await _setup(hass, outdoor=5.0)
    await coordinator.async_set_temperature(temperature=21, hvac_mode=HVAC_HEAT)
    await hass.async_block_till_done()

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    reloaded = entry.runtime_data
    assert reloaded is not coordinator
    assert reloaded.data.desired.hvac_mode == HVAC_HEAT
    assert reloaded.data.desired.target_temperature == 21
    assert reloaded.data.active_targets == frozenset({Target.RADIATOR})


async def _setup_with_active_radiator(hass, **data: Any):
    """Set up an entry whose radiator is already heating."""
    hass.states.async_set(
        RADIATOR,
        HVAC_HEAT,
        {
            "hvac_modes": [HVAC_HEAT],
            "hvac_action": "heating",
            "temperature": 20,
            "min_temp": 7,
            "max_temp": 35,
        },
    )
    hass.states.async_set(AC, STATE_OFF, {"hvac_modes": [HVAC_HEAT, "cool"]})
    hass.states.async_set(OUTDOOR, "5.0", {"unit_of_measurement": "°C"})

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Test Router",
        data=_entry_data(**data),
        unique_id="test-router",
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    assert coordinator.data.active_targets == frozenset({Target.RADIATOR})
    return entry, coordinator


async def _set_radiator(hass, state: str, **attrs: Any) -> None:
    hass.states.async_set(
        RADIATOR,
        state,
        {
            "hvac_modes": [HVAC_HEAT],
            "temperature": 20,
            "min_temp": 7,
            "max_temp": 35,
            **attrs,
        },
    )
    await hass.async_block_till_done()


async def test_handover_waits_for_idle_then_starts_new_target(hass) -> None:
    """The normal handover path waits for idle, stops, then starts."""
    _entry, coordinator = await _setup_with_active_radiator(hass)

    hass.states.async_set(OUTDOOR, "15.0", {"unit_of_measurement": "°C"})
    await coordinator.async_recalculate()
    await hass.async_block_till_done()
    assert coordinator.data.handover_state == "pending"
    assert coordinator.data.pending_target is Target.AC

    await _set_radiator(hass, HVAC_HEAT, hvac_action="idle")
    await coordinator.async_recalculate()
    await hass.async_block_till_done()
    assert coordinator.data.handover_state in ("pending", "stopping_old")

    await coordinator.async_recalculate()
    await hass.async_block_till_done()
    assert coordinator.data.handover_state == "stopping_old"

    await _set_radiator(hass, STATE_OFF)
    await coordinator.async_recalculate()
    await hass.async_block_till_done()

    assert coordinator.data.active_targets == frozenset({Target.AC})
    assert coordinator.data.handover_state == "steady"
    assert coordinator.data.pending_target is None


async def test_handover_off_confirm_timeout_becomes_conflict(hass, monkeypatch) -> None:
    """A target that stays on after the off command aborts the handover."""
    from custom_components.climaterouter import coordinator as coordinator_module

    _entry, coordinator = await _setup_with_active_radiator(hass)
    events = async_capture_events(hass, EVENT_HANDOVER_ABORTED)

    hass.states.async_set(OUTDOOR, "15.0", {"unit_of_measurement": "°C"})
    await coordinator.async_recalculate()
    await _set_radiator(hass, HVAC_HEAT, hvac_action="idle")
    await coordinator.async_recalculate()
    await coordinator.async_recalculate()
    await hass.async_block_till_done()
    assert coordinator.data.handover_state == "stopping_old"

    # dt_util.utcnow is a partial bound at import time, so freezegun cannot
    # move it; shift the coordinator's clock directly instead.
    now = coordinator_module.dt_util.utcnow()
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now + timedelta(seconds=2))
    await coordinator.async_recalculate()

    # Do not drain scheduled updates here: a fresh evaluation would immediately
    # begin a new handover and hide the abort.
    assert coordinator.data.handover_state == "conflict"
    assert coordinator.data.pending_target is None
    assert events and events[0].data["error"] == "off_confirm_timeout"


async def test_handover_reverts_when_route_changes_back(hass) -> None:
    """A pending handover is cancelled if the route returns to the old target."""
    _entry, coordinator = await _setup_with_active_radiator(hass)

    hass.states.async_set(OUTDOOR, "15.0", {"unit_of_measurement": "°C"})
    await coordinator.async_recalculate()
    assert coordinator.data.handover_state == "pending"

    hass.states.async_set(OUTDOOR, "5.0", {"unit_of_measurement": "°C"})
    await coordinator.async_recalculate()
    await hass.async_block_till_done()

    assert coordinator.data.active_targets == frozenset({Target.RADIATOR})
    assert coordinator.data.handover_state == "steady"
    assert coordinator.data.pending_target is None


async def test_manual_deadline_survives_reload(hass) -> None:
    """An active manual timer is restored after an unload/setup cycle."""
    entry, coordinator = await _setup(hass, outdoor=5.0)
    await coordinator.async_set_temperature(temperature=20, hvac_mode=HVAC_HEAT)
    await coordinator.async_enter_manual_mode(temperature=23, duration_minutes=30)
    await hass.async_block_till_done()
    until = coordinator.data.manual_mode.until
    assert coordinator.data.manual_mode.timer_minutes == 30

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    manual = entry.runtime_data.data.manual_mode
    assert manual is not None
    assert manual.timer_minutes == 30
    assert manual.until == until
    assert manual.desired.target_temperature == 23


async def test_boost_deadline_survives_reload(hass) -> None:
    """An active boost and its deadline are restored after a reload."""
    entry, coordinator = await _setup(hass, outdoor=5.0, boost_enabled=True)
    await coordinator.async_set_temperature(temperature=20, hvac_mode=HVAC_HEAT)
    await coordinator.async_set_boost(duration_minutes=10)
    await hass.async_block_till_done()
    until = coordinator.data.boost_until
    assert until is not None

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    reloaded = entry.runtime_data
    assert reloaded.data.boost_until == until
    assert reloaded.data.active_targets == frozenset({Target.RADIATOR, Target.AC})


async def test_restored_desired_waits_for_targets(hass) -> None:
    """A restored desired state does not crash while targets are missing."""
    entry, coordinator = await _setup(hass, outdoor=5.0)
    await coordinator.async_set_temperature(temperature=20, hvac_mode=HVAC_HEAT)
    await hass.async_block_till_done()

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    for entity_id in (RADIATOR, AC, OUTDOOR):
        hass.states.async_remove(entity_id)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    reloaded = entry.runtime_data
    assert reloaded.data.desired.target_temperature == 20
    assert reloaded.data.active_targets == frozenset()

    _set_entities(hass, outdoor=5.0)
    await reloaded.async_recalculate()
    await hass.async_block_till_done()

    assert reloaded.data.active_targets == frozenset({Target.RADIATOR})


async def test_lock_blocks_only_user_commands(hass) -> None:
    """The UI lock rejects user commands but leaves automations running."""
    _entry, coordinator = await _setup(hass, outdoor=5.0, lock_enabled=True, lock_code="1234")
    await coordinator.async_lock()
    assert coordinator.data.locked is True

    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_temperature(temperature=21, hvac_mode=HVAC_HEAT, context=USER)

    await coordinator.async_set_temperature(temperature=21, hvac_mode=HVAC_HEAT)
    assert coordinator.data.desired.target_temperature == 21

    with pytest.raises(HomeAssistantError):
        await coordinator.async_unlock(code="0000")

    await coordinator.async_unlock(code="1234")
    assert coordinator.data.locked is False
    await coordinator.async_set_temperature(temperature=22, context=USER)
    assert coordinator.data.manual_mode is not None


async def test_detects_setpoint_mismatch(hass, freezer) -> None:
    """An external setpoint change is reported under the monitor policy."""
    _entry, coordinator = await _setup(hass, outdoor=5.0, conflict_policy="monitor")
    await coordinator.async_set_temperature(temperature=20, hvac_mode=HVAC_HEAT)
    await hass.async_block_till_done()

    hass.states.async_set(
        RADIATOR,
        HVAC_HEAT,
        {
            "hvac_modes": [HVAC_HEAT],
            "hvac_action": "heating",
            "temperature": 25,
            "min_temp": 7,
            "max_temp": 35,
        },
    )
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=3))
    await coordinator.async_recalculate()
    await hass.async_block_till_done()

    conflicts = coordinator.data.conflicts
    assert any(conflict.type == "setpoint_mismatch" for conflict in conflicts)
    assert coordinator.data.conflict_count >= 1


async def test_boost_runs_both_targets_and_cancels_back(hass) -> None:
    """Boost activates both targets and cancelling returns to normal routing."""
    _entry, coordinator = await _setup(hass, outdoor=5.0, boost_enabled=True)
    await coordinator.async_set_temperature(temperature=20, hvac_mode=HVAC_HEAT)
    await hass.async_block_till_done()
    assert coordinator.data.active_targets == frozenset({Target.RADIATOR})

    await coordinator.async_set_boost(duration_minutes=10)
    await hass.async_block_till_done()

    assert coordinator.data.boost_until is not None
    assert coordinator.data.active_targets == frozenset({Target.RADIATOR, Target.AC})
    assert coordinator.data.handover_state == "boost"

    await coordinator.async_cancel_boost()
    await hass.async_block_till_done()

    assert coordinator.data.boost_until is None
    assert coordinator.data.active_targets == frozenset({Target.RADIATOR})
    assert coordinator.data.handover_state == "steady"


async def test_boost_requires_the_feature_flag(hass) -> None:
    """Boost is rejected unless it is enabled in the options."""
    _entry, coordinator = await _setup(hass, outdoor=5.0)
    await coordinator.async_set_temperature(temperature=20, hvac_mode=HVAC_HEAT)

    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_boost(duration_minutes=10)


async def test_force_handover_completes_despite_active_old_target(hass) -> None:
    """Forcing a handover skips the wait for the old target to idle."""
    hass.states.async_set(
        RADIATOR,
        HVAC_HEAT,
        {
            "hvac_modes": [HVAC_HEAT],
            "hvac_action": "heating",
            "temperature": 19,
            "min_temp": 7,
            "max_temp": 35,
        },
    )
    hass.states.async_set(AC, STATE_OFF, {"hvac_modes": [HVAC_HEAT, "cool"]})
    hass.states.async_set(OUTDOOR, "5.0", {"unit_of_measurement": "°C"})

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Test Router",
        data=_entry_data(),
        unique_id="test-router",
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    assert coordinator.data.active_targets == frozenset({Target.RADIATOR})

    hass.states.async_set(OUTDOOR, "15.0", {"unit_of_measurement": "°C"})
    await coordinator.async_recalculate()
    assert coordinator.data.pending_target is Target.AC

    await coordinator.async_force_handover()
    await hass.async_block_till_done()

    assert coordinator.data.active_targets == frozenset({Target.AC})
    assert coordinator.data.handover_state == "steady"


async def test_manual_timer_expiry_returns_to_schedule(hass, monkeypatch) -> None:
    """An expired manual timer drops back to the scheduled setpoint."""
    from custom_components.climaterouter import coordinator as coordinator_module

    events = async_capture_events(hass, EVENT_MANUAL_MODE_ENDED)
    _entry, coordinator = await _setup(hass, outdoor=5.0)
    await coordinator.async_set_temperature(temperature=20, hvac_mode=HVAC_HEAT)
    await coordinator.async_enter_manual_mode(temperature=23, duration_minutes=30)
    await hass.async_block_till_done()

    manual = coordinator.data.manual_mode
    assert manual is not None
    assert manual.until is not None

    monkeypatch.setattr(
        coordinator_module.dt_util,
        "utcnow",
        lambda: manual.until + timedelta(seconds=1),
    )
    await coordinator._async_manual_expired(coordinator_module.dt_util.utcnow())
    await hass.async_block_till_done()

    assert coordinator.data.manual_mode is None
    assert coordinator.data.desired.target_temperature == 20
    assert events and events[0].data["cause"] == "expired"


async def test_manual_timer_expiry_without_schedule_keeps_current_mode(hass, monkeypatch) -> None:
    """With no schedule to return to, an expired timer keeps the current state."""
    from custom_components.climaterouter import coordinator as coordinator_module

    _entry, coordinator = await _setup(hass, outdoor=5.0)
    await coordinator.async_enter_manual_mode(
        hvac_mode=HVAC_HEAT,
        duration_minutes=30,
        context=USER,
    )
    await coordinator.async_set_temperature(temperature=23, context=USER)
    await hass.async_block_till_done()

    manual = coordinator.data.manual_mode
    assert manual is not None
    assert manual.baseline.is_empty is True
    assert manual.until is not None

    monkeypatch.setattr(
        coordinator_module.dt_util,
        "utcnow",
        lambda: manual.until + timedelta(seconds=1),
    )
    await coordinator._async_manual_expired(coordinator_module.dt_util.utcnow())
    await hass.async_block_till_done()

    assert coordinator.data.manual_mode is None
    assert coordinator.data.desired.hvac_mode == HVAC_HEAT
    assert coordinator.data.desired.target_temperature == 23
    assert coordinator.data.active_targets == frozenset({Target.RADIATOR})


async def test_boost_expiry_returns_to_single_target(hass, monkeypatch) -> None:
    """An expired boost ends both-target routing and emits the end event."""
    from custom_components.climaterouter import coordinator as coordinator_module

    events = async_capture_events(hass, EVENT_BOOST_ENDED)
    _entry, coordinator = await _setup(hass, outdoor=5.0, boost_enabled=True)
    await coordinator.async_set_temperature(temperature=20, hvac_mode=HVAC_HEAT)
    await coordinator.async_set_boost(duration_minutes=10)
    await hass.async_block_till_done()

    until = coordinator.data.boost_until
    assert until is not None
    assert coordinator.data.active_targets == frozenset({Target.RADIATOR, Target.AC})

    monkeypatch.setattr(
        coordinator_module.dt_util,
        "utcnow",
        lambda: until + timedelta(seconds=1),
    )
    await coordinator._async_boost_expired(coordinator_module.dt_util.utcnow())
    await hass.async_block_till_done()

    assert coordinator.data.boost_until is None
    assert coordinator.data.handover_state == "steady"
    assert coordinator.data.active_targets == frozenset({Target.RADIATOR})
    assert events and events[0].data["cause"] == "expired"


async def test_unlock_schedules_auto_relock(hass) -> None:
    """Unlocking schedules the configured automatic relock."""
    _entry, coordinator = await _setup(hass, outdoor=5.0, lock_enabled=True)
    await coordinator.async_lock()
    assert coordinator.data.locked is True

    await coordinator.async_unlock()
    assert coordinator.data.locked is False
    assert coordinator._auto_relock_at is not None

    coordinator._cancel_auto_relock()
    await coordinator._async_auto_relock(dt_util.utcnow())
    assert coordinator.data.locked is True


async def test_auto_relock_deadline_survives_reload(hass) -> None:
    """The pending auto-relock deadline is restored after a reload."""
    entry, coordinator = await _setup(hass, outdoor=5.0, lock_enabled=True)
    await coordinator.async_lock()
    await coordinator.async_unlock()
    until = coordinator._auto_relock_at
    assert until is not None

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    reloaded = entry.runtime_data
    assert reloaded._auto_relock_at is not None
    assert abs((reloaded._auto_relock_at - until).total_seconds()) < 5
    assert reloaded.data.locked is False


async def test_conflict_reassert_reenforces_desired_setpoint(hass, monkeypatch) -> None:
    """The reassert policy resends the desired setpoint after the grace period."""
    from custom_components.climaterouter import coordinator as coordinator_module

    _entry, coordinator = await _setup(hass, outdoor=5.0, conflict_policy="reassert")
    calls = async_mock_service(hass, "climate", "set_temperature")
    await coordinator.async_set_temperature(temperature=20, hvac_mode=HVAC_HEAT)
    await hass.async_block_till_done()
    calls.clear()

    hass.states.async_set(
        RADIATOR,
        HVAC_HEAT,
        {
            "hvac_modes": [HVAC_HEAT],
            "hvac_action": "heating",
            "temperature": 25,
            "min_temp": 7,
            "max_temp": 35,
        },
    )
    await hass.async_block_till_done()
    await coordinator.async_evaluate()
    await hass.async_block_till_done()
    assert not any(call.data.get("temperature") == 20 for call in calls)

    # Move past the settle window so the mismatch is detected, then past the
    # reassert grace period so the desired setpoint is sent again.
    base = coordinator_module.dt_util.utcnow()
    clock = {"now": base + timedelta(seconds=2)}
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: clock["now"])

    await coordinator.async_evaluate()
    await hass.async_block_till_done()
    assert coordinator.data.conflicts
    assert not any(call.data.get("temperature") == 20 for call in calls)

    clock["now"] = base + timedelta(seconds=CONFLICT_REASSERT_GRACE + 3)
    await coordinator.async_evaluate()
    await hass.async_block_till_done()

    assert any(call.data.get("temperature") == 20 for call in calls)


async def test_conflict_adopt_updates_baseline(hass, monkeypatch) -> None:
    """The adopt policy accepts an external setpoint as the new desired value."""
    from custom_components.climaterouter import coordinator as coordinator_module

    _entry, coordinator = await _setup(hass, outdoor=5.0, conflict_policy="adopt")
    await coordinator.async_set_temperature(temperature=20, hvac_mode=HVAC_HEAT)
    await hass.async_block_till_done()

    hass.states.async_set(
        RADIATOR,
        HVAC_HEAT,
        {
            "hvac_modes": [HVAC_HEAT],
            "hvac_action": "heating",
            "temperature": 25,
            "min_temp": 7,
            "max_temp": 35,
        },
    )
    await hass.async_block_till_done()

    # Skip the settle window that follows our own service calls.
    base = coordinator_module.dt_util.utcnow()
    monkeypatch.setattr(
        coordinator_module.dt_util,
        "utcnow",
        lambda: base + timedelta(seconds=2),
    )
    await coordinator.async_recalculate()
    await hass.async_block_till_done()

    assert coordinator.data.desired.target_temperature == 25
    assert coordinator.data.conflict_count == 0


async def test_both_targets_on_auto_resolve_stops_spare(hass, monkeypatch) -> None:
    """Both-on detection can stop the idle spare target automatically."""
    from custom_components.climaterouter import coordinator as coordinator_module

    _entry, coordinator = await _setup(hass, outdoor=5.0, auto_resolve_simultaneous=True)
    calls = async_mock_service(hass, "climate", "set_hvac_mode")
    await coordinator.async_set_temperature(temperature=20, hvac_mode=HVAC_HEAT)
    await hass.async_block_till_done()

    hass.states.async_set(
        RADIATOR,
        HVAC_HEAT,
        {
            "hvac_modes": [HVAC_HEAT],
            "hvac_action": "heating",
            "temperature": 20,
            "min_temp": 7,
            "max_temp": 35,
        },
    )
    hass.states.async_set(
        AC,
        HVAC_HEAT,
        {
            "hvac_modes": [HVAC_HEAT, "cool"],
            "hvac_action": "idle",
            "temperature": 20,
            "min_temp": 16,
            "max_temp": 30,
        },
    )
    await hass.async_block_till_done()

    # Skip the settle window that follows our own service calls.
    base = coordinator_module.dt_util.utcnow()
    monkeypatch.setattr(
        coordinator_module.dt_util,
        "utcnow",
        lambda: base + timedelta(seconds=2),
    )
    await coordinator.async_recalculate()
    await hass.async_block_till_done()

    assert any(conflict.type == "both_targets_on" for conflict in coordinator.data.conflicts)
    assert any(
        call.data.get("entity_id") == AC and call.data.get("hvac_mode") == "off" for call in calls
    )


async def test_startup_with_both_targets_active_reports_conflict(hass) -> None:
    """Two targets already heating at startup are adopted with a conflict state."""
    hass.states.async_set(
        RADIATOR,
        HVAC_HEAT,
        {
            "hvac_modes": [HVAC_HEAT],
            "hvac_action": "heating",
            "temperature": 20,
            "min_temp": 7,
            "max_temp": 35,
        },
    )
    hass.states.async_set(
        AC,
        HVAC_HEAT,
        {
            "hvac_modes": [HVAC_HEAT, "cool"],
            "hvac_action": "heating",
            "temperature": 20,
            "min_temp": 16,
            "max_temp": 30,
        },
    )
    hass.states.async_set(OUTDOOR, "5.0", {"unit_of_measurement": "°C"})

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Test Router",
        data=_entry_data(),
        unique_id="test-router",
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator = entry.runtime_data
    assert coordinator.data.active_targets == frozenset({Target.RADIATOR, Target.AC})
    assert coordinator.data.handover_state == "conflict"
    assert coordinator.data.route_reason == "startup_conflict"


async def test_conflict_history_and_clear(hass, monkeypatch) -> None:
    """Clearing a conflict records it as resolved and fires the event."""
    from custom_components.climaterouter import coordinator as coordinator_module

    detected = async_capture_events(hass, EVENT_CONFLICT_DETECTED)
    cleared = async_capture_events(hass, EVENT_CONFLICT_CLEARED)
    _entry, coordinator = await _setup(hass, outdoor=5.0)
    await coordinator.async_set_temperature(temperature=20, hvac_mode=HVAC_HEAT)
    await hass.async_block_till_done()

    hass.states.async_set(
        RADIATOR,
        HVAC_HEAT,
        {
            "hvac_modes": [HVAC_HEAT],
            "hvac_action": "heating",
            "temperature": 25,
            "min_temp": 7,
            "max_temp": 35,
        },
    )
    await hass.async_block_till_done()

    base = coordinator_module.dt_util.utcnow()
    monkeypatch.setattr(
        coordinator_module.dt_util,
        "utcnow",
        lambda: base + timedelta(seconds=2),
    )
    await coordinator.async_evaluate()
    await hass.async_block_till_done()

    assert coordinator.data.conflict_count == 1
    assert coordinator.data.conflicts
    assert detected

    await coordinator.async_clear_conflicts()
    await hass.async_block_till_done()

    assert coordinator.data.conflicts == ()
    assert coordinator.conflict_history[-1].resolved is True
    assert cleared


async def test_watchdog_expires_manual_and_boost(hass, monkeypatch) -> None:
    """The periodic watchdog ends expired manual mode and boost."""
    from custom_components.climaterouter import coordinator as coordinator_module

    manual_events = async_capture_events(hass, EVENT_MANUAL_MODE_ENDED)
    boost_events = async_capture_events(hass, EVENT_BOOST_ENDED)
    _entry, coordinator = await _setup(
        hass,
        outdoor=5.0,
        boost_enabled=True,
    )
    await coordinator.async_set_temperature(temperature=20, hvac_mode=HVAC_HEAT)
    await coordinator.async_enter_manual_mode(temperature=23, duration_minutes=30)
    await coordinator.async_set_boost(duration_minutes=10)
    await hass.async_block_till_done()

    manual = coordinator.data.manual_mode
    boost_until = coordinator.data.boost_until
    assert manual is not None and manual.until is not None
    assert boost_until is not None

    later = max(manual.until, boost_until) + timedelta(seconds=1)
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: later)
    await coordinator._async_watchdog(later)
    await hass.async_block_till_done()

    assert coordinator.data.manual_mode is None
    assert coordinator.data.boost_until is None
    assert manual_events and manual_events[0].data["cause"] == "expired"
    assert boost_events and boost_events[0].data["cause"] == "expired"


async def test_inactive_target_on_is_reported(hass, monkeypatch) -> None:
    """A spare target that is on while the route expects it off is flagged."""
    from custom_components.climaterouter import coordinator as coordinator_module

    _entry, coordinator = await _setup(hass, outdoor=5.0, auto_resolve_idle_targets=False)
    await coordinator.async_set_temperature(temperature=20, hvac_mode=HVAC_HEAT)
    await hass.async_block_till_done()

    # The radiator drops out while the AC comes on idle: exactly one target is
    # on, and it is not the one the router still considers active.
    hass.states.async_set(
        RADIATOR,
        STATE_OFF,
        {"hvac_modes": [HVAC_HEAT], "min_temp": 7, "max_temp": 35},
    )
    hass.states.async_set(
        AC,
        HVAC_HEAT,
        {
            "hvac_modes": [HVAC_HEAT, "cool"],
            "hvac_action": "idle",
            "temperature": 20,
            "min_temp": 16,
            "max_temp": 30,
        },
    )
    await hass.async_block_till_done()

    base = coordinator_module.dt_util.utcnow()
    monkeypatch.setattr(
        coordinator_module.dt_util,
        "utcnow",
        lambda: base + timedelta(seconds=2),
    )
    await coordinator.async_evaluate()
    await hass.async_block_till_done()

    assert any(
        conflict.type == "inactive_target_on" and conflict.target is Target.AC
        for conflict in coordinator.data.conflicts
    )


async def test_boost_expiry_waits_for_active_spare(hass, monkeypatch) -> None:
    """Expiring boost starts a handover instead of interrupting the spare."""
    from custom_components.climaterouter import coordinator as coordinator_module

    events = async_capture_events(hass, EVENT_HANDOVER_STARTED)
    _entry, coordinator = await _setup(hass, outdoor=5.0, boost_enabled=True)
    await coordinator.async_set_temperature(temperature=20, hvac_mode=HVAC_HEAT)

    hass.states.async_set(
        RADIATOR,
        HVAC_HEAT,
        {
            "hvac_modes": [HVAC_HEAT],
            "hvac_action": "heating",
            "temperature": 20,
            "min_temp": 7,
            "max_temp": 35,
        },
    )
    hass.states.async_set(
        AC,
        HVAC_HEAT,
        {
            "hvac_modes": [HVAC_HEAT, "cool"],
            "hvac_action": "heating",
            "temperature": 20,
            "min_temp": 16,
            "max_temp": 30,
        },
    )
    await hass.async_block_till_done()
    await coordinator.async_set_boost(duration_minutes=10)
    await hass.async_block_till_done()

    until = coordinator.data.boost_until
    assert until is not None
    monkeypatch.setattr(
        coordinator_module.dt_util,
        "utcnow",
        lambda: until + timedelta(seconds=1),
    )
    await coordinator._async_boost_expired(coordinator_module.dt_util.utcnow())
    await hass.async_block_till_done()

    assert coordinator.data.boost_until is None
    assert coordinator.data.handover_state == "pending"
    assert coordinator.data.pending_target is Target.RADIATOR
    assert any(event.data["reason"] == "boost_end" for event in events)


async def test_command_validation_errors(hass) -> None:
    """Invalid commands are rejected before they reach a target."""
    _entry, coordinator = await _setup(hass, outdoor=5.0)

    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_temperature()
    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_hvac_mode("dry")
    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_route_override("space")
    with pytest.raises(HomeAssistantError):
        await coordinator.async_force_handover()
    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_manual_timer(10)


async def test_boost_validation_errors(hass) -> None:
    """Boost rejects invalid durations, targets, and target states."""
    _entry, coordinator = await _setup(hass, outdoor=5.0, boost_enabled=True)

    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_boost(duration_minutes=10)

    await coordinator.async_set_temperature(temperature=20, hvac_mode=HVAC_HEAT)
    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_boost(targets="radiator")
    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_boost(duration_minutes=0)
    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_boost(duration_minutes=100000)

    hass.states.async_set(
        AC,
        HVAC_COOL,
        {
            "hvac_modes": [HVAC_HEAT, HVAC_COOL],
            "hvac_action": "cooling",
            "temperature": 20,
            "min_temp": 16,
            "max_temp": 30,
        },
    )
    await hass.async_block_till_done()
    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_boost(duration_minutes=10)

    hass.states.async_set(AC, "unavailable")
    await hass.async_block_till_done()
    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_boost(duration_minutes=10)


async def test_manual_duration_validation_and_timer_toggle(hass) -> None:
    """Manual duration is bounded and the timer can be enabled or cleared."""
    _entry, coordinator = await _setup(hass, outdoor=5.0)
    await coordinator.async_set_temperature(temperature=20, hvac_mode=HVAC_HEAT)

    await coordinator.async_enter_manual_mode(temperature=22, context=USER)
    assert coordinator.data.manual_mode is not None
    assert coordinator.data.manual_mode.timer_minutes == coordinator.config.default_manual_minutes

    with pytest.raises(HomeAssistantError):
        await coordinator.async_enter_manual_mode(
            temperature=22,
            duration_minutes=100000,
            context=USER,
        )

    await coordinator.async_set_manual_timer(minutes=15, context=USER)
    assert coordinator.data.manual_mode is not None
    assert coordinator.data.manual_mode.timer_minutes == 15
    await coordinator.async_set_manual_timer(minutes=0, context=USER)
    assert coordinator.data.manual_mode is not None
    assert coordinator.data.manual_mode.timer_minutes is None

    await coordinator.async_return_to_schedule()


async def test_lock_requires_the_feature_flag(hass) -> None:
    """Lock and unlock are rejected when the feature is disabled."""
    _entry, coordinator = await _setup(hass, outdoor=5.0)

    with pytest.raises(HomeAssistantError):
        await coordinator.async_lock()
    with pytest.raises(HomeAssistantError):
        await coordinator.async_unlock()


async def test_conflict_clears_after_quiet_period(hass, monkeypatch) -> None:
    """A conflict is cleared automatically once it stays resolved long enough."""
    from custom_components.climaterouter import coordinator as coordinator_module

    cleared = async_capture_events(hass, EVENT_CONFLICT_CLEARED)
    _entry, coordinator = await _setup(hass, outdoor=5.0)
    await coordinator.async_set_temperature(temperature=20, hvac_mode=HVAC_HEAT)
    await hass.async_block_till_done()

    hass.states.async_set(
        RADIATOR,
        HVAC_HEAT,
        {
            "hvac_modes": [HVAC_HEAT],
            "hvac_action": "heating",
            "temperature": 25,
            "min_temp": 7,
            "max_temp": 35,
        },
    )
    await hass.async_block_till_done()

    base = coordinator_module.dt_util.utcnow()
    clock = {"now": base + timedelta(seconds=2)}
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: clock["now"])
    await coordinator.async_evaluate()
    await hass.async_block_till_done()
    assert coordinator.data.conflicts

    # Stop the mismatch. The state-change evaluation records when the conflict
    # disappeared (at ``base + 2``), which starts the clear-after window.
    hass.states.async_set(
        RADIATOR,
        HVAC_HEAT,
        {
            "hvac_modes": [HVAC_HEAT],
            "hvac_action": "heating",
            "temperature": 20,
            "min_temp": 7,
            "max_temp": 35,
        },
    )
    await hass.async_block_till_done()

    # Still inside the window: the conflict is kept.
    clock["now"] = base + timedelta(seconds=CONFLICT_CLEAR_AFTER - 10)
    await coordinator.async_evaluate()
    await hass.async_block_till_done()
    assert coordinator.data.conflicts

    # Past the window: the conflict is cleared and the event fires.
    clock["now"] = base + timedelta(seconds=CONFLICT_CLEAR_AFTER + 5)
    await coordinator.async_evaluate()
    await hass.async_block_till_done()

    assert coordinator.data.conflicts == ()
    assert cleared


async def test_auto_relock_deadline_expires_on_startup(hass, monkeypatch) -> None:
    """A reload after the auto-relock deadline locks the router immediately."""
    from custom_components.climaterouter import coordinator as coordinator_module

    entry, coordinator = await _setup(hass, outdoor=5.0, lock_enabled=True)
    await coordinator.async_lock()
    await coordinator.async_unlock()
    until = coordinator._auto_relock_at
    assert until is not None
    coordinator._cancel_auto_relock()

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    monkeypatch.setattr(
        coordinator_module.dt_util,
        "utcnow",
        lambda: until + timedelta(seconds=1),
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    reloaded = entry.runtime_data
    assert reloaded.data.locked is True
    assert reloaded._auto_relock_at is None


async def test_lock_b_defers_automation_commands(hass) -> None:
    """Manual mode always defers schedule moves, not applies them."""
    from homeassistant.core import Context

    # A legacy manual_blocks_schedule=False must not re-enable scheduler writes.
    _entry, coordinator = await _setup(hass, outdoor=5.0, manual_blocks_schedule=False)
    await coordinator.async_set_temperature(temperature=20, hvac_mode=HVAC_HEAT)
    await coordinator.async_enter_manual_mode(temperature=23, context=USER)

    # A scheduler setpoint is remembered as the baseline but the manual value wins.
    await coordinator.async_set_temperature(temperature=22, context=Context())
    manual = coordinator.data.manual_mode
    assert manual is not None
    assert manual.desired.target_temperature == 23
    assert coordinator.data.desired.target_temperature == 23
    assert coordinator._baseline.target_temperature == 22

    # A scheduler off must not stop manual mode either.
    await coordinator.async_set_hvac_mode(HVAC_OFF, context=Context())
    manual = coordinator.data.manual_mode
    assert manual is not None
    assert manual.desired.hvac_mode == HVAC_HEAT
    assert coordinator.data.desired.hvac_mode == HVAC_HEAT
    assert coordinator._baseline.hvac_mode == HVAC_OFF

    # Automations still cannot change manual mode itself.
    with pytest.raises(HomeAssistantError):
        await coordinator.async_enter_manual_mode(temperature=24, context=Context())

    await coordinator.async_set_temperature(temperature=24, context=USER)
    assert coordinator.data.manual_mode is not None
    assert coordinator.data.manual_mode.desired.target_temperature == 24


async def test_deferred_scheduler_off_is_applied_when_manual_expires(hass, monkeypatch) -> None:
    """A scheduler off during manual mode is the state manual mode returns to."""
    from homeassistant.core import Context

    from custom_components.climaterouter import coordinator as coordinator_module

    _entry, coordinator = await _setup(hass, outdoor=5.0)
    await coordinator.async_set_temperature(temperature=20, hvac_mode=HVAC_HEAT)
    await coordinator.async_enter_manual_mode(temperature=23, duration_minutes=30, context=USER)
    await coordinator.async_set_hvac_mode(HVAC_OFF, context=Context())
    await hass.async_block_till_done()

    manual = coordinator.data.manual_mode
    assert manual is not None and manual.until is not None
    assert coordinator.data.desired.hvac_mode == HVAC_HEAT

    monkeypatch.setattr(
        coordinator_module.dt_util,
        "utcnow",
        lambda: manual.until + timedelta(seconds=1),
    )
    await coordinator._async_manual_expired(coordinator_module.dt_util.utcnow())
    await hass.async_block_till_done()

    assert coordinator.data.manual_mode is None
    assert coordinator.data.desired.hvac_mode == HVAC_OFF
    assert coordinator.data.active_targets == frozenset()


async def test_manual_mode_reasserts_direct_target_changes(hass) -> None:
    """An external write to the active target does not beat manual mode."""
    _entry, coordinator = await _setup(hass, outdoor=5.0)
    calls_temp = async_mock_service(hass, "climate", "set_temperature")
    calls_mode = async_mock_service(hass, "climate", "set_hvac_mode")
    await coordinator.async_set_temperature(temperature=20, hvac_mode=HVAC_HEAT)
    await coordinator.async_enter_manual_mode(temperature=23, context=USER)
    await hass.async_block_till_done()
    calls_temp.clear()
    calls_mode.clear()

    # A scheduler/automation writes directly to the VTherm instead of the proxy.
    hass.states.async_set(
        RADIATOR,
        HVAC_HEAT,
        {
            "hvac_modes": [HVAC_HEAT],
            "hvac_action": "heating",
            "temperature": 18,
            "min_temp": 7,
            "max_temp": 35,
        },
    )
    await hass.async_block_till_done()
    await coordinator.async_evaluate()
    await hass.async_block_till_done()

    assert calls_temp and calls_temp[-1].data["temperature"] == 23
    assert coordinator.data.manual_mode is not None
    assert coordinator.data.desired.target_temperature == 23

    # Turning the underlying target off must not end manual mode either.
    calls_mode.clear()
    hass.states.async_set(
        RADIATOR,
        STATE_OFF,
        {"hvac_modes": [HVAC_HEAT], "min_temp": 7, "max_temp": 35},
    )
    await hass.async_block_till_done()
    await coordinator.async_evaluate()
    await hass.async_block_till_done()

    assert calls_mode and calls_mode[-1].data["hvac_mode"] == HVAC_HEAT
    assert coordinator.data.manual_mode is not None
    assert coordinator.data.desired.hvac_mode == HVAC_HEAT


async def test_user_direct_target_change_updates_manual_value(hass) -> None:
    """A user move on the VTherm card updates manual mode instead of being undone."""
    _entry, coordinator = await _setup(hass, outdoor=5.0)
    calls_temp = async_mock_service(hass, "climate", "set_temperature")
    await coordinator.async_set_temperature(temperature=20, hvac_mode=HVAC_HEAT)
    await coordinator.async_enter_manual_mode(temperature=23, duration_minutes=30, context=USER)
    await hass.async_block_till_done()
    hass.states.async_set(
        RADIATOR,
        HVAC_HEAT,
        {
            "hvac_modes": [HVAC_HEAT],
            "hvac_action": "heating",
            "temperature": 23,
            "min_temp": 7,
            "max_temp": 35,
        },
    )
    await hass.async_block_till_done()
    manual = coordinator.data.manual_mode
    assert manual is not None and manual.until is not None
    deadline = manual.until
    calls_temp.clear()

    # The user drags the underlying thermostat card instead of the proxy.
    hass.states.async_set(
        RADIATOR,
        HVAC_HEAT,
        {
            "hvac_modes": [HVAC_HEAT],
            "hvac_action": "heating",
            "temperature": 24,
            "min_temp": 7,
            "max_temp": 35,
        },
        context=USER,
    )
    await hass.async_block_till_done()

    manual = coordinator.data.manual_mode
    assert manual is not None
    assert manual.desired.target_temperature == 24
    # A direct user move keeps the running timer instead of restarting it.
    assert manual.until == deadline
    assert coordinator.data.desired.target_temperature == 24
    # The adopted value is already on the target, so nothing is written back.
    assert not calls_temp

    # A scheduler write without a user is still re-asserted away.
    hass.states.async_set(
        RADIATOR,
        HVAC_HEAT,
        {"hvac_modes": [HVAC_HEAT], "temperature": 18, "min_temp": 7, "max_temp": 35},
    )
    await hass.async_block_till_done()
    await coordinator.async_evaluate()
    await hass.async_block_till_done()

    assert calls_temp and calls_temp[-1].data["temperature"] == 24
    assert coordinator.data.manual_mode is not None
    assert coordinator.data.desired.target_temperature == 24


async def test_user_direct_target_change_starts_manual_mode(hass) -> None:
    """A user move on the active VTherm card starts manual mode on its own."""
    _entry, coordinator = await _setup(hass, outdoor=5.0)
    await coordinator.async_set_temperature(temperature=20, hvac_mode=HVAC_HEAT)
    await hass.async_block_till_done()
    hass.states.async_set(
        RADIATOR,
        HVAC_HEAT,
        {"hvac_modes": [HVAC_HEAT], "temperature": 20, "min_temp": 7, "max_temp": 35},
    )
    await hass.async_block_till_done()
    assert coordinator.data.manual_mode is None

    hass.states.async_set(
        RADIATOR,
        HVAC_HEAT,
        {"hvac_modes": [HVAC_HEAT], "temperature": 24, "min_temp": 7, "max_temp": 35},
        context=USER,
    )
    await hass.async_block_till_done()

    manual = coordinator.data.manual_mode
    assert manual is not None
    assert manual.desired.target_temperature == 24
    assert manual.timer_minutes == coordinator.config.default_manual_minutes
    assert manual.baseline.target_temperature == 20
    assert coordinator.data.desired.target_temperature == 24


async def test_manual_mode_carries_over_handover(hass) -> None:
    """A manual setpoint survives the handover to the other target."""
    _entry, coordinator = await _setup_with_active_radiator(hass)
    await coordinator.async_set_temperature(temperature=23, context=USER)

    hass.states.async_set(OUTDOOR, "15.0", {"unit_of_measurement": "°C"})
    await coordinator.async_recalculate()
    await _set_radiator(hass, HVAC_HEAT, hvac_action="idle")
    await coordinator.async_recalculate()
    await coordinator.async_recalculate()
    await _set_radiator(hass, STATE_OFF)
    await coordinator.async_recalculate()
    await hass.async_block_till_done()

    assert coordinator.data.active_targets == frozenset({Target.AC})
    assert coordinator.data.manual_mode is not None
    assert coordinator.data.manual_mode.desired.target_temperature == 23
    assert coordinator.data.desired.target_temperature == 23


async def test_fan_mode_is_stored_while_the_ac_is_inactive(hass) -> None:
    """Fan is stored from the AC but never sent to the radiator."""
    _entry, coordinator = await _setup(hass, outdoor=5.0)
    hass.states.async_set(
        AC,
        STATE_OFF,
        {
            "hvac_modes": [HVAC_HEAT, HVAC_COOL],
            "fan_modes": ["low", "high"],
            "fan_mode": "low",
            "min_temp": 16,
            "max_temp": 30,
        },
    )
    await coordinator.async_set_temperature(temperature=21, hvac_mode=HVAC_HEAT)
    await hass.async_block_till_done()
    assert coordinator.data.active_targets == frozenset({Target.RADIATOR})

    calls = async_mock_service(hass, "climate", "set_fan_mode")
    await coordinator.async_set_fan_mode("high")
    await hass.async_block_till_done()

    assert calls == []
    assert coordinator.data.desired.fan_mode == "high"
    assert coordinator.data.fan_modes == ("low", "high")
    assert coordinator.data.manual_mode is None


async def test_fan_mode_is_replayed_when_the_ac_starts(hass) -> None:
    """The stored fan setting is applied when a handover starts the AC."""
    _entry, coordinator = await _setup(hass, outdoor=5.0)
    hass.states.async_set(
        AC,
        STATE_OFF,
        {
            "hvac_modes": [HVAC_HEAT, HVAC_COOL],
            "fan_modes": ["low", "high"],
            "fan_mode": "low",
            "min_temp": 16,
            "max_temp": 30,
        },
    )
    await coordinator.async_set_temperature(temperature=21, hvac_mode=HVAC_HEAT)
    await hass.async_block_till_done()
    assert coordinator.data.active_targets == frozenset({Target.RADIATOR})

    calls = async_mock_service(hass, "climate", "set_fan_mode")
    await coordinator.async_set_fan_mode("high")
    await hass.async_block_till_done()
    assert calls == []

    await coordinator.async_set_route_override(ROUTE_AC)
    await hass.async_block_till_done()

    assert coordinator.data.active_targets == frozenset({Target.AC})
    assert any(call.data == {"entity_id": AC, "fan_mode": "high"} for call in calls)


async def test_fan_mode_validation(hass) -> None:
    """An unsupported fan mode or an unavailable AC is rejected."""
    _entry, coordinator = await _setup(hass)
    hass.states.async_set(
        AC,
        STATE_OFF,
        {
            "hvac_modes": [HVAC_HEAT, HVAC_COOL],
            "fan_modes": ["low", "high"],
            "min_temp": 16,
            "max_temp": 30,
        },
    )
    await coordinator.async_recalculate()
    await hass.async_block_till_done()

    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_fan_mode("turbo")

    hass.states.async_set(AC, "unavailable")
    await coordinator.async_recalculate()
    await hass.async_block_till_done()
    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_fan_mode("low")


async def test_manual_mode_pauses_and_resumes_velair(hass) -> None:
    """Velair is paused on manual start and resumed on the proxy when it ends."""
    _entry, coordinator = await _setup(hass, velair_enabled=True)
    pause = async_mock_service(hass, "velair", "pause")
    resume = async_mock_service(hass, "velair", "resume_automatic_control")

    await coordinator.async_enter_manual_mode(temperature=22, duration_minutes=30, context=USER)
    await hass.async_block_till_done()

    assert len(pause) == 1
    assert pause[0].data == {"duration_minutes": 30}
    assert resume == []
    assert coordinator.climate_entity_id is not None

    # A further move must not pause Velair again.
    await coordinator.async_set_temperature(temperature=23, context=USER)
    await hass.async_block_till_done()
    assert len(pause) == 1

    await coordinator.async_return_to_schedule()
    await hass.async_block_till_done()

    assert len(resume) == 1
    assert resume[-1].data == {"entity_id": coordinator.climate_entity_id}


async def test_velair_pause_uses_the_remaining_manual_minutes(hass, monkeypatch) -> None:
    """Velair is paused for the time left, not for the original duration."""
    from custom_components.climaterouter import coordinator as coordinator_module

    entry, coordinator = await _setup(hass, velair_enabled=True)
    pause = async_mock_service(hass, "velair", "pause")
    async_mock_service(hass, "velair", "resume_automatic_control")

    await coordinator.async_enter_manual_mode(temperature=22, duration_minutes=45, context=USER)
    await hass.async_block_till_done()
    assert pause[-1].data == {"duration_minutes": 45}

    # Advance the coordinator clock by eight minutes and reload so the manual
    # session is restored from its absolute deadline with 37 minutes left.
    base = coordinator_module.dt_util.utcnow()
    monkeypatch.setattr(
        coordinator_module.dt_util,
        "utcnow",
        lambda: base + timedelta(minutes=8),
    )
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert pause[-1].data == {"duration_minutes": 37}

    restored = entry.runtime_data
    await restored.async_set_manual_timer(minutes=25, context=USER)
    await hass.async_block_till_done()
    assert pause[-1].data == {"duration_minutes": 25}

    # Switching the countdown off leaves Velair paused without a deadline.
    await restored.async_set_manual_timer(minutes=0, context=USER)
    await hass.async_block_till_done()
    assert pause[-1].data == {}


async def test_velair_calls_are_opt_in(hass) -> None:
    """Without the option, ClimateRouter leaves Velair alone."""
    _entry, coordinator = await _setup(hass)
    pause = async_mock_service(hass, "velair", "pause")
    resume = async_mock_service(hass, "velair", "resume_automatic_control")

    await coordinator.async_enter_manual_mode(temperature=22, duration_minutes=30, context=USER)
    await coordinator.async_return_to_schedule()
    await hass.async_block_till_done()

    assert pause == []
    assert resume == []


DEVICE_AC = "climate.device_ac"


def _idle_ac_attributes(**overrides: Any) -> dict[str, Any]:
    """Return VTherm attributes for an idle heat episode."""
    attrs: dict[str, Any] = {
        "hvac_modes": [HVAC_HEAT, HVAC_COOL],
        "hvac_action": "idle",
        "min_temp": 16,
        "max_temp": 30,
        "preset_temperatures": {
            "frost_temp": 7,
            "eco_temp": 17,
            "comfort_temp": 21,
        },
        "vtherm_over_climate": {"underlying_entities": [DEVICE_AC]},
    }
    attrs.update(overrides)
    return attrs


async def _active_ac(hass, **data: Any):
    """Set up an entry routed to the AC in heat mode."""
    _entry, coordinator = await _setup(hass, outdoor=15.0, **data)
    hass.states.async_set(
        DEVICE_AC,
        HVAC_HEAT,
        {"temperature": 21, "min_temp": 16, "max_temp": 30},
    )
    await coordinator.async_set_temperature(temperature=21, hvac_mode=HVAC_HEAT)
    await coordinator.async_set_route_override(ROUTE_AC)
    await hass.async_block_till_done()
    assert coordinator.data.active_targets == frozenset({Target.AC})
    return _entry, coordinator


def _bypass_calls(calls, entity_id: str = DEVICE_AC):
    """Filter climate.set_temperature calls sent to the device thermostat."""
    return [call for call in calls if call.data.get("entity_id") == entity_id]


async def test_ac_idle_bypass_writes_the_preset_temperature(hass) -> None:
    """An idle AC VTherm pushes its frost setpoint to the device thermostat."""
    _entry, coordinator = await _active_ac(hass, ac_idle_bypass_enabled=True)
    calls = async_mock_service(hass, "climate", "set_temperature")

    hass.states.async_set(AC, HVAC_HEAT, _idle_ac_attributes())
    await coordinator.async_recalculate()
    await hass.async_block_till_done()

    bypass = _bypass_calls(calls)
    assert len(bypass) == 1
    assert bypass[0].data == {"entity_id": DEVICE_AC, "temperature": 7}

    # A repeated evaluation of the same idle episode must not repeat the write.
    await coordinator.async_recalculate()
    await hass.async_block_till_done()
    assert len(_bypass_calls(calls)) == 1


async def test_ac_idle_bypass_reapplies_after_a_heating_episode(hass) -> None:
    """The next idle episode writes the setpoint again."""
    _entry, coordinator = await _active_ac(hass, ac_idle_bypass_enabled=True)
    calls = async_mock_service(hass, "climate", "set_temperature")

    hass.states.async_set(AC, HVAC_HEAT, _idle_ac_attributes())
    await coordinator.async_recalculate()
    await hass.async_block_till_done()
    assert len(_bypass_calls(calls)) == 1

    # The VTherm restores its own setpoint when heating resumes.
    hass.states.async_set(DEVICE_AC, HVAC_HEAT, {"temperature": 21, "min_temp": 16, "max_temp": 30})
    hass.states.async_set(AC, HVAC_HEAT, _idle_ac_attributes(hvac_action="heating"))
    await coordinator.async_recalculate()
    await hass.async_block_till_done()
    assert len(_bypass_calls(calls)) == 1

    hass.states.async_set(AC, HVAC_HEAT, _idle_ac_attributes())
    await coordinator.async_recalculate()
    await hass.async_block_till_done()
    assert len(_bypass_calls(calls)) == 2


async def test_ac_idle_bypass_is_opt_in(hass) -> None:
    """Without the option nothing is written below the VTherm."""
    _entry, coordinator = await _active_ac(hass)
    calls = async_mock_service(hass, "climate", "set_temperature")

    hass.states.async_set(AC, HVAC_HEAT, _idle_ac_attributes())
    await coordinator.async_recalculate()
    await hass.async_block_till_done()

    assert _bypass_calls(calls) == []


async def test_ac_idle_bypass_only_applies_to_idle_heat(hass) -> None:
    """A missing preset or a heating VTherm leaves the device alone."""
    _entry, coordinator = await _active_ac(hass, ac_idle_bypass_enabled=True)
    calls = async_mock_service(hass, "climate", "set_temperature")

    hass.states.async_set(AC, HVAC_HEAT, _idle_ac_attributes(hvac_action="heating"))
    await coordinator.async_recalculate()
    await hass.async_block_till_done()
    assert _bypass_calls(calls) == []

    # A VTherm without preset temperatures cannot provide a setpoint.
    attrs = _idle_ac_attributes()
    attrs.pop("preset_temperatures")
    hass.states.async_set(AC, HVAC_HEAT, attrs)
    await coordinator.async_recalculate()
    await hass.async_block_till_done()
    assert _bypass_calls(calls) == []


async def test_ac_idle_bypass_uses_configured_entity_and_preset(hass) -> None:
    """An explicit entity overrides detection and the preset selects the value."""
    device = "climate.device_ac_2"
    _entry, coordinator = await _active_ac(
        hass,
        ac_idle_bypass_enabled=True,
        ac_idle_bypass_entity_id=device,
        ac_idle_bypass_preset="comfort",
    )
    hass.states.async_set(device, HVAC_HEAT, {"temperature": 19})
    calls = async_mock_service(hass, "climate", "set_temperature")

    hass.states.async_set(AC, HVAC_HEAT, _idle_ac_attributes())
    await coordinator.async_recalculate()
    await hass.async_block_till_done()

    assert _bypass_calls(calls, DEVICE_AC) == []
    bypass = _bypass_calls(calls, device)
    assert len(bypass) == 1
    assert bypass[0].data == {"entity_id": device, "temperature": 21}


async def test_read_only_is_off_by_default(hass) -> None:
    """Without configuration the router keeps writing normally."""
    _entry, coordinator = await _setup(hass)
    assert coordinator.data.effective_read_only == READ_ONLY_OFF


async def test_soft_read_only_shows_the_command_without_writing(hass) -> None:
    """Soft read-only keeps the proxy optimistic but never writes the target."""
    _entry, coordinator = await _setup(hass, read_only_mode=READ_ONLY_SOFT)
    set_temperature = async_mock_service(hass, "climate", "set_temperature")
    set_hvac_mode = async_mock_service(hass, "climate", "set_hvac_mode")

    await coordinator.async_set_temperature(temperature=23, hvac_mode=HVAC_HEAT)
    await hass.async_block_till_done()

    assert set_temperature == []
    assert set_hvac_mode == []
    assert coordinator.data.effective_read_only == READ_ONLY_SOFT
    assert coordinator.data.active_targets == frozenset({Target.RADIATOR})

    state = hass.states.get(coordinator.climate_entity_id)
    assert state is not None
    assert state.state == HVAC_HEAT
    assert state.attributes["temperature"] == 23


async def test_hard_read_only_mirrors_the_target_and_dismisses_commands(hass) -> None:
    """Hard read-only exposes the real target state, not the proxy command."""
    _entry, coordinator = await _setup(hass, read_only_mode=READ_ONLY_HARD)
    hass.states.async_set(
        RADIATOR,
        HVAC_HEAT,
        {
            "hvac_modes": [HVAC_HEAT],
            "hvac_action": "heating",
            "temperature": 20,
            "min_temp": 7,
            "max_temp": 35,
        },
    )
    await coordinator.async_recalculate()
    await hass.async_block_till_done()
    set_temperature = async_mock_service(hass, "climate", "set_temperature")
    set_hvac_mode = async_mock_service(hass, "climate", "set_hvac_mode")

    await coordinator.async_set_temperature(temperature=23, hvac_mode=HVAC_HEAT, context=USER)
    await hass.async_block_till_done()

    assert set_temperature == []
    assert set_hvac_mode == []
    assert coordinator.data.effective_read_only == READ_ONLY_HARD
    assert coordinator.data.active_targets == frozenset({Target.RADIATOR})

    state = hass.states.get(coordinator.climate_entity_id)
    assert state is not None
    assert state.state == HVAC_HEAT
    assert state.attributes["temperature"] == 20
    assert state.attributes["effective_read_only"] == READ_ONLY_HARD


async def test_manual_mode_allows_user_writes_even_with_runtime_read_only(hass) -> None:
    """Manual mode is not read-only: a user command still writes to the target."""
    _entry, coordinator = await _setup(hass)
    await coordinator.async_set_temperature(temperature=20, hvac_mode=HVAC_HEAT, context=USER)
    await coordinator.async_set_read_only_mode(READ_ONLY_HARD)
    calls = async_mock_service(hass, "climate", "set_temperature")

    await coordinator.async_enter_manual_mode(temperature=22, duration_minutes=30, context=USER)
    await hass.async_block_till_done()

    assert calls
    assert coordinator.data.manual_mode is not None
    assert coordinator.data.effective_read_only == READ_ONLY_OFF
    assert coordinator.data.desired.target_temperature == 22


async def test_runtime_read_only_mode_survives_reload(hass) -> None:
    """The read-only select is runtime state and persists across a reload."""
    entry, coordinator = await _setup(hass)
    await coordinator.async_set_read_only_mode(READ_ONLY_HARD)
    await hass.async_block_till_done()

    assert coordinator.read_only_mode == READ_ONLY_HARD
    assert coordinator.data.read_only_mode == READ_ONLY_HARD

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    reloaded = entry.runtime_data
    assert reloaded is not coordinator
    assert reloaded.read_only_mode == READ_ONLY_HARD
    assert reloaded.data.effective_read_only == READ_ONLY_HARD


async def test_manual_mode_drives_the_scheduler_pause_switch(hass) -> None:
    """The configured pause switch follows manual mode start and end."""
    hass.states.async_set("switch.chauffage_pause", STATE_OFF)
    _entry, coordinator = await _setup(
        hass, scheduler_pause_switch_entity_id="switch.chauffage_pause"
    )
    turn_on = async_mock_service(hass, "homeassistant", "turn_on")
    turn_off = async_mock_service(hass, "homeassistant", "turn_off")

    await coordinator.async_enter_manual_mode(temperature=22, duration_minutes=30, context=USER)
    await hass.async_block_till_done()

    assert len(turn_on) == 1
    assert turn_on[0].data["entity_id"] == "switch.chauffage_pause"
    assert turn_off == []

    await coordinator.async_return_to_schedule()
    await hass.async_block_till_done()

    assert len(turn_off) == 1
    assert turn_off[0].data["entity_id"] == "switch.chauffage_pause"


async def test_inverted_pause_switch_signals_free_instead_of_busy(hass) -> None:
    """The invert option turns the switch off in manual mode and on when free."""
    hass.states.async_set("switch.chauffage_pause", STATE_ON)
    _entry, coordinator = await _setup(
        hass,
        scheduler_pause_switch_entity_id="switch.chauffage_pause",
        scheduler_pause_switch_invert=True,
    )
    turn_on = async_mock_service(hass, "homeassistant", "turn_on")
    turn_off = async_mock_service(hass, "homeassistant", "turn_off")

    await coordinator.async_enter_manual_mode(temperature=22, duration_minutes=30, context=USER)
    await hass.async_block_till_done()

    assert len(turn_off) == 1
    assert turn_off[0].data["entity_id"] == "switch.chauffage_pause"
    assert turn_on == []

    await coordinator.async_return_to_schedule()
    await hass.async_block_till_done()

    assert len(turn_on) == 1
    assert turn_on[0].data["entity_id"] == "switch.chauffage_pause"
    assert len(turn_off) == 1


async def test_off_preset_ends_manual_mode_and_stops_the_targets(hass) -> None:
    """The off preset ends manual mode and switches the underlying climates off."""
    _entry, coordinator = await _setup(hass)
    await coordinator.async_set_temperature(temperature=20, hvac_mode=HVAC_HEAT)
    await coordinator.async_enter_manual_mode(temperature=22, duration_minutes=30, context=USER)
    await hass.async_block_till_done()
    assert coordinator.data.manual_mode is not None

    await coordinator.async_set_preset_mode(PRESET_OFF, context=USER)
    await hass.async_block_till_done()

    assert coordinator.data.manual_mode is None
    assert coordinator.data.off_preset_active is True
    assert coordinator.data.active_targets == frozenset()
    # The proxy keeps the manual setpoint and its heating mode instead of
    # copying the off state from the targets.
    assert coordinator.data.desired.hvac_mode == HVAC_HEAT
    assert coordinator.data.desired.target_temperature == 22


async def test_off_preset_stops_the_targets_and_keeps_the_proxy_on(hass) -> None:
    """The off preset mirrors nothing: mode stays heat, the action turns off."""
    _entry, coordinator = await _setup(hass)
    calls = async_mock_service(hass, "climate", "set_hvac_mode")
    async_mock_service(hass, "climate", "set_temperature")
    async_mock_service(hass, "climate", "set_preset_mode")

    await coordinator.async_set_temperature(temperature=21, hvac_mode=HVAC_HEAT)
    await hass.async_block_till_done()
    assert coordinator.data.active_targets == frozenset({Target.RADIATOR})

    hass.states.async_set(
        RADIATOR,
        HVAC_HEAT,
        {
            "hvac_modes": [HVAC_HEAT],
            "hvac_action": "heating",
            "temperature": 21,
            "current_temperature": 19.5,
            "min_temp": 7,
            "max_temp": 35,
        },
    )
    await hass.async_block_till_done()

    await coordinator.async_set_preset_mode(PRESET_OFF)
    await hass.async_block_till_done()

    assert coordinator.data.off_preset_active is True
    assert coordinator.data.desired.hvac_mode == HVAC_HEAT
    assert coordinator.data.desired.target_temperature == 21
    assert coordinator.data.active_targets == frozenset()
    assert coordinator.data.route_reason == "off_preset"
    assert any(
        call.data.get("entity_id") == RADIATOR and call.data.get("hvac_mode") == HVAC_OFF
        for call in calls
    )

    climate = hass.states.get(coordinator.climate_entity_id)
    assert climate is not None
    assert climate.state == HVAC_HEAT
    assert climate.attributes["hvac_action"] == "off"
    assert climate.attributes["preset_mode"] == PRESET_OFF
    assert climate.attributes["temperature"] == 21
    assert climate.attributes["off_preset_active"] is True


async def test_off_preset_keeps_the_dial_without_routing(hass) -> None:
    """A new setpoint is remembered while off, but nothing is routed."""
    _entry, coordinator = await _setup(hass)
    calls = async_mock_service(hass, "climate", "set_temperature")
    async_mock_service(hass, "climate", "set_hvac_mode")

    await coordinator.async_set_temperature(temperature=21, hvac_mode=HVAC_HEAT)
    await hass.async_block_till_done()
    await coordinator.async_set_preset_mode(PRESET_OFF)
    await hass.async_block_till_done()
    calls.clear()

    await coordinator.async_set_temperature(temperature=23, context=USER)
    await hass.async_block_till_done()

    assert coordinator.data.off_preset_active is True
    assert coordinator.data.desired.target_temperature == 23
    assert coordinator.data.active_targets == frozenset()
    assert coordinator.data.manual_mode is None
    assert calls == []

    climate = hass.states.get(coordinator.climate_entity_id)
    assert climate is not None
    assert climate.attributes["temperature"] == 23


async def test_off_preset_returns_to_heating_on_the_next_preset(hass) -> None:
    """A live preset such as comfort starts the active climate again."""
    _entry, coordinator = await _setup(hass)
    async_mock_service(hass, "climate", "set_hvac_mode")
    async_mock_service(hass, "climate", "set_temperature")
    async_mock_service(hass, "climate", "set_preset_mode")

    await coordinator.async_set_temperature(temperature=21, hvac_mode=HVAC_HEAT)
    await hass.async_block_till_done()
    await coordinator.async_set_preset_mode(PRESET_OFF)
    await hass.async_block_till_done()
    assert coordinator.data.active_targets == frozenset()

    await coordinator.async_set_preset_mode("comfort")
    await hass.async_block_till_done()

    assert coordinator.data.off_preset_active is False
    assert coordinator.data.desired.hvac_mode == HVAC_HEAT
    assert coordinator.data.desired.preset_mode == "comfort"
    assert coordinator.data.active_targets == frozenset({Target.RADIATOR})


async def test_off_preset_returns_to_heating_on_a_mode_change(hass) -> None:
    """Switching the proxy back to heat routes to the active climate."""
    _entry, coordinator = await _setup(hass)
    async_mock_service(hass, "climate", "set_hvac_mode")
    async_mock_service(hass, "climate", "set_temperature")

    await coordinator.async_set_temperature(temperature=21, hvac_mode=HVAC_HEAT)
    await hass.async_block_till_done()
    await coordinator.async_set_preset_mode(PRESET_OFF)
    await hass.async_block_till_done()
    assert coordinator.data.active_targets == frozenset()

    await coordinator.async_turn_on(context=USER)
    await hass.async_block_till_done()

    assert coordinator.data.off_preset_active is False
    assert coordinator.data.active_targets == frozenset({Target.RADIATOR})


async def test_off_preset_never_copies_an_off_state_from_the_targets(hass) -> None:
    """The proxy stays on even when the underlying climate is already off."""
    _entry, coordinator = await _setup(hass)
    async_mock_service(hass, "climate", "set_hvac_mode")
    await coordinator.async_set_temperature(temperature=21, hvac_mode=HVAC_HEAT)
    await hass.async_block_till_done()

    # The underlying VTherm switched itself off. That must not reach the proxy.
    hass.states.async_set(
        RADIATOR,
        HVAC_OFF,
        {
            "hvac_modes": [HVAC_HEAT],
            "temperature": 21,
            "current_temperature": 19.0,
            "min_temp": 7,
            "max_temp": 35,
        },
    )
    await hass.async_block_till_done()

    await coordinator.async_set_preset_mode(PRESET_OFF)
    await hass.async_block_till_done()

    assert coordinator.data.off_preset_active is True
    assert coordinator.data.desired.hvac_mode == HVAC_HEAT
    assert coordinator.data.desired.target_temperature == 21
    assert coordinator.data.active_targets == frozenset()

    climate = hass.states.get(coordinator.climate_entity_id)
    assert climate is not None
    assert climate.state == HVAC_HEAT
    assert climate.attributes["preset_mode"] == PRESET_OFF
    assert climate.attributes["active_target"] == "none"
    assert climate.attributes["route_target"] == "radiator"
    # Without an active route the radiator sensor provides the temperature.
    assert climate.attributes["current_temperature"] == 19.0


async def test_off_preset_can_be_disabled(hass) -> None:
    """The synthetic off preset is only advertised when it is enabled."""
    _entry, coordinator = await _setup(hass, off_preset_enabled=False)

    assert PRESET_OFF not in coordinator.data.preset_modes

    await coordinator.async_set_temperature(temperature=20, hvac_mode=HVAC_HEAT)
    await coordinator.async_set_preset_mode(PRESET_OFF)
    await hass.async_block_till_done()

    # A direct off-preset call remains a safe off command even when hidden.
    assert coordinator.data.off_preset_active is False
    assert coordinator.data.desired.hvac_mode == HVAC_OFF


async def test_off_preset_is_deferred_for_a_scheduler_during_manual_mode(hass) -> None:
    """A schedule off preset is remembered and applied when manual mode ends."""
    _entry, coordinator = await _setup(hass)
    async_mock_service(hass, "climate", "set_hvac_mode")
    await coordinator.async_set_temperature(temperature=20, hvac_mode=HVAC_HEAT)
    await coordinator.async_enter_manual_mode(temperature=22, duration_minutes=30, context=USER)
    await hass.async_block_till_done()

    await coordinator.async_set_preset_mode(PRESET_OFF)
    await hass.async_block_till_done()

    # Manual mode keeps heating; the off preset only takes effect afterwards.
    assert coordinator.data.manual_mode is not None
    assert coordinator.data.off_preset_active is False
    assert coordinator.data.desired.hvac_mode == HVAC_HEAT

    await coordinator.async_return_to_schedule()
    await hass.async_block_till_done()

    assert coordinator.data.manual_mode is None
    assert coordinator.data.off_preset_active is True
    assert coordinator.data.desired.hvac_mode == HVAC_HEAT
    assert coordinator.data.active_targets == frozenset()


async def test_off_preset_survives_a_reload_without_re_enabling_the_target(hass) -> None:
    """The off mode is restored after a restart and never starts a target."""
    entry, coordinator = await _setup(hass)
    async_mock_service(hass, "climate", "set_hvac_mode")
    await coordinator.async_set_temperature(temperature=21, hvac_mode=HVAC_HEAT)
    await hass.async_block_till_done()
    await coordinator.async_set_preset_mode(PRESET_OFF)
    await hass.async_block_till_done()

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    reloaded = entry.runtime_data
    assert reloaded is not coordinator
    assert reloaded.data.off_preset_active is True
    assert reloaded.data.desired.hvac_mode == HVAC_HEAT
    assert reloaded.data.desired.target_temperature == 21
    assert reloaded.data.active_targets == frozenset()


async def test_hvac_off_still_turns_the_proxy_off(hass) -> None:
    """An explicit HVAC off is different from the off preset: everything stops."""
    _entry, coordinator = await _setup(hass)
    async_mock_service(hass, "climate", "set_hvac_mode")
    await coordinator.async_set_temperature(temperature=21, hvac_mode=HVAC_HEAT)
    await hass.async_block_till_done()

    await coordinator.async_set_hvac_mode(HVAC_OFF, context=USER)
    await hass.async_block_till_done()

    assert coordinator.data.off_preset_active is False
    assert coordinator.data.desired.hvac_mode == HVAC_OFF
    assert coordinator.data.active_targets == frozenset()

    climate = hass.states.get(coordinator.climate_entity_id)
    assert climate is not None
    assert climate.state == HVAC_OFF
    assert climate.attributes["hvac_action"] == "off"


async def test_single_climate_routes_to_the_only_target(hass) -> None:
    """A single-thermostat entry bypasses outdoor routing and the AC."""
    _entry, coordinator = await _setup(
        hass,
        ac_entity_id="",
        outdoor_sensor_entity_id="",
    )
    calls = async_mock_service(hass, "climate", "set_hvac_mode")
    async_mock_service(hass, "climate", "set_temperature")

    await coordinator.async_set_temperature(temperature=21, hvac_mode=HVAC_HEAT)
    await hass.async_block_till_done()

    assert coordinator.data.configured_targets == frozenset({Target.RADIATOR})
    assert coordinator.data.active_targets == frozenset({Target.RADIATOR})
    assert coordinator.data.route_reason == "single_target"
    assert coordinator.route_override_options == ["auto", "radiator"]
    assert HVAC_COOL not in coordinator.data.hvac_modes
    assert calls
    assert {call.data["entity_id"] for call in calls} == {RADIATOR}


def _thermostat_state(
    hvac_mode: str,
    *,
    temperature: float | None = 21,
    action: str | None = None,
    guard: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return the attributes of a fake VTherm in one state."""
    attrs: dict[str, Any] = {
        "hvac_modes": [HVAC_HEAT, HVAC_COOL],
        "min_temp": 7,
        "max_temp": 35,
        "current_temperature": 19.5,
    }
    if temperature is not None:
        attrs["temperature"] = temperature
    if action is not None:
        attrs["hvac_action"] = action
    if guard is not None:
        attrs["specific_states"] = guard
    return attrs


async def _start_radiator_heating(hass, coordinator) -> None:
    """Start the radiator and let the fake VTherm report that it is heating."""
    await coordinator.async_set_temperature(temperature=21, hvac_mode=HVAC_HEAT)
    await hass.async_block_till_done()
    hass.states.async_set(RADIATOR, HVAC_HEAT, _thermostat_state(HVAC_HEAT, action="heating"))
    await hass.async_block_till_done()


async def test_auto_stopped_target_keeps_the_route_and_the_proxy_on(hass) -> None:
    """A target that auto-stops keeps the route; the proxy stays on and idles."""
    _entry, coordinator = await _setup(hass, outdoor=5.0)
    calls_mode = async_mock_service(hass, "climate", "set_hvac_mode")
    async_mock_service(hass, "climate", "set_temperature")
    await _start_radiator_heating(hass, coordinator)
    assert coordinator.data.active_targets == frozenset({Target.RADIATOR})
    calls_mode.clear()

    # VTherm's auto start/stop switches the radiator off on its own.
    hass.states.async_set(
        RADIATOR,
        HVAC_OFF,
        _thermostat_state(HVAC_OFF, guard={"hvac_off_reason": "auto_start_stop"}),
    )
    await hass.async_block_till_done()
    await coordinator.async_evaluate()
    await hass.async_block_till_done()

    # Nothing is written and nothing is restarting the target.
    assert calls_mode == []
    assert coordinator.data.self_stopped_targets == frozenset({Target.RADIATOR})
    assert coordinator.data.self_stopped[0].reason == "auto_start_stop"
    # The route and the active target are preserved.
    assert coordinator.data.active_targets == frozenset({Target.RADIATOR})
    assert coordinator.data.route_reason in ("outdoor_cold", "hysteresis")
    # A legitimate device stop is not a conflict.
    assert coordinator.data.conflicts == ()

    climate = hass.states.get(coordinator.climate_entity_id)
    assert climate is not None
    assert climate.state == HVAC_HEAT
    assert climate.attributes["hvac_action"] == "off"
    assert climate.attributes["active_target"] == "radiator"
    assert climate.attributes["self_stopped"] == [
        {
            "target": "radiator",
            "reason": "auto_start_stop",
            "since": climate.attributes["self_stopped"][0]["since"],
        }
    ]


async def test_auto_stopped_target_resumes_by_itself(hass) -> None:
    """When the target comes back the router picks it up again."""
    _entry, coordinator = await _setup(hass, outdoor=5.0)
    async_mock_service(hass, "climate", "set_hvac_mode")
    async_mock_service(hass, "climate", "set_temperature")
    await _start_radiator_heating(hass, coordinator)
    hass.states.async_set(
        RADIATOR,
        HVAC_OFF,
        _thermostat_state(HVAC_OFF, guard={"hvac_off_reason": "auto_start_stop"}),
    )
    await hass.async_block_till_done()
    assert coordinator.data.self_stopped_targets == frozenset({Target.RADIATOR})

    # VTherm's auto start brings it back.
    hass.states.async_set(RADIATOR, HVAC_HEAT, _thermostat_state(HVAC_HEAT, action="heating"))
    await hass.async_block_till_done()

    assert coordinator.data.self_stopped == ()
    assert coordinator.data.active_targets == frozenset({Target.RADIATOR})
    climate = hass.states.get(coordinator.climate_entity_id)
    assert climate is not None
    assert climate.state == HVAC_HEAT
    assert climate.attributes["hvac_action"] == "heating"


async def test_inhibited_radiator_keeps_the_route_without_commands(hass) -> None:
    """An inhibited radiator (DHW charging) is not restarted and not a conflict."""
    _entry, coordinator = await _setup(hass, outdoor=5.0)
    calls_mode = async_mock_service(hass, "climate", "set_hvac_mode")
    await _start_radiator_heating(hass, coordinator)
    calls_mode.clear()

    # VTherm inhibition keeps the thermostat in heat but stops the device.
    hass.states.async_set(
        RADIATOR,
        HVAC_HEAT,
        _thermostat_state(
            HVAC_HEAT,
            action="idle",
            guard={"is_inhibited": True, "hvac_mode_reason": "none"},
        ),
    )
    await hass.async_block_till_done()
    await coordinator.async_evaluate()
    await hass.async_block_till_done()

    assert calls_mode == []
    assert coordinator.data.self_stopped[0].reason == "inhibit"
    assert coordinator.data.active_targets == frozenset({Target.RADIATOR})
    assert coordinator.data.conflicts == ()
    climate = hass.states.get(coordinator.climate_entity_id)
    assert climate is not None
    assert climate.state == HVAC_HEAT
    assert climate.attributes["hvac_action"] == "off"


async def test_dhw_inhibition_that_switches_the_mode_off_is_kept(hass) -> None:
    """A reason of "none" is not a guard; a plain off of a driven target is kept."""
    _entry, coordinator = await _setup(hass, outdoor=5.0)
    async_mock_service(hass, "climate", "set_hvac_mode")
    await _start_radiator_heating(hass, coordinator)

    hass.states.async_set(
        RADIATOR,
        HVAC_OFF,
        _thermostat_state(HVAC_OFF, guard={"hvac_off_reason": "none"}),
    )
    await hass.async_block_till_done()
    await coordinator.async_evaluate()
    await hass.async_block_till_done()

    # "none" is not a guard, but the target was being driven and stopped
    # itself, so it is still respected instead of being restarted.
    assert coordinator.data.self_stopped[0].reason == "off"
    assert coordinator.data.active_targets == frozenset({Target.RADIATOR})


async def test_auto_stopped_target_is_not_restarted_after_a_restart(hass) -> None:
    """A restart keeps the hold instead of starting the target again."""
    entry, coordinator = await _setup(hass, outdoor=5.0)
    calls_mode = async_mock_service(hass, "climate", "set_hvac_mode")
    await _start_radiator_heating(hass, coordinator)
    hass.states.async_set(
        RADIATOR,
        HVAC_OFF,
        _thermostat_state(HVAC_OFF, guard={"hvac_off_reason": "auto_start_stop"}),
    )
    await hass.async_block_till_done()
    calls_mode.clear()

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    reloaded = entry.runtime_data
    assert reloaded is not coordinator
    assert reloaded.data.self_stopped_targets == frozenset({Target.RADIATOR})
    assert reloaded.data.active_targets == frozenset({Target.RADIATOR})
    assert [call.data for call in calls_mode if call.data.get("hvac_mode") == HVAC_HEAT] == []


async def test_mode_command_reasserts_a_self_stopped_target(hass) -> None:
    """A mode command is a deliberate request and starts the target again."""
    _entry, coordinator = await _setup(hass, outdoor=5.0)
    calls_mode = async_mock_service(hass, "climate", "set_hvac_mode")
    await _start_radiator_heating(hass, coordinator)
    hass.states.async_set(
        RADIATOR,
        HVAC_OFF,
        _thermostat_state(HVAC_OFF, guard={"hvac_off_reason": "auto_start_stop"}),
    )
    await hass.async_block_till_done()
    assert coordinator.data.self_stopped_targets == frozenset({Target.RADIATOR})
    calls_mode.clear()

    await coordinator.async_set_hvac_mode(HVAC_HEAT, context=USER)
    await hass.async_block_till_done()

    assert coordinator.data.self_stopped == ()
    assert any(
        call.data.get("entity_id") == RADIATOR and call.data.get("hvac_mode") == HVAC_HEAT
        for call in calls_mode
    )


async def test_scheduler_setpoint_does_not_fight_a_self_stopped_target(hass) -> None:
    """A schedule setpoint updates the value without restarting the target."""
    _entry, coordinator = await _setup(hass, outdoor=5.0)
    calls_mode = async_mock_service(hass, "climate", "set_hvac_mode")
    calls_temp = async_mock_service(hass, "climate", "set_temperature")
    await _start_radiator_heating(hass, coordinator)
    hass.states.async_set(
        RADIATOR,
        HVAC_OFF,
        _thermostat_state(HVAC_OFF, guard={"hvac_off_reason": "auto_start_stop"}),
    )
    await hass.async_block_till_done()
    calls_mode.clear()
    calls_temp.clear()

    await coordinator.async_set_temperature(temperature=22)
    await hass.async_block_till_done()

    assert calls_mode == []
    assert coordinator.data.self_stopped_targets == frozenset({Target.RADIATOR})
    assert coordinator.data.desired.target_temperature == 22
    assert coordinator.data.active_targets == frozenset({Target.RADIATOR})


async def test_auto_stopped_target_moves_the_route_when_outdoor_changes(hass) -> None:
    """A hold does not pin the route: a warmer outdoor sensor hands over."""
    _entry, coordinator = await _setup(hass, outdoor=5.0)
    calls_mode = async_mock_service(hass, "climate", "set_hvac_mode")
    async_mock_service(hass, "climate", "set_temperature")
    await _start_radiator_heating(hass, coordinator)
    hass.states.async_set(
        RADIATOR,
        HVAC_OFF,
        _thermostat_state(HVAC_OFF, guard={"hvac_off_reason": "auto_start_stop"}),
    )
    await hass.async_block_till_done()
    calls_mode.clear()

    hass.states.async_set(OUTDOOR, "12.0", {"unit_of_measurement": "°C"})
    await hass.async_block_till_done()
    await coordinator.async_recalculate()
    await hass.async_block_till_done()
    # The AC VTherm confirms the start the router asked for.
    hass.states.async_set(AC, HVAC_HEAT, _thermostat_state(HVAC_HEAT, action="heating"))
    await hass.async_block_till_done()

    assert coordinator.data.active_targets == frozenset({Target.AC})
    assert any(
        call.data.get("entity_id") == AC and call.data.get("hvac_mode") == HVAC_HEAT
        for call in calls_mode
    )
    # The stopped radiator is not restarted, and its own stop is remembered.
    assert [
        call.data
        for call in calls_mode
        if call.data.get("entity_id") == RADIATOR and call.data.get("hvac_mode") == HVAC_HEAT
    ] == []
    assert coordinator.data.self_stopped_targets == frozenset({Target.RADIATOR})


async def test_route_moves_to_an_inhibited_target_without_starting_it(hass) -> None:
    """Handing over to an inhibited target does not force it on."""
    _entry, coordinator = await _setup(hass, outdoor=12.0)
    calls_mode = async_mock_service(hass, "climate", "set_hvac_mode")
    async_mock_service(hass, "climate", "set_temperature")
    await coordinator.async_set_temperature(temperature=21, hvac_mode=HVAC_HEAT)
    await hass.async_block_till_done()
    hass.states.async_set(AC, HVAC_HEAT, _thermostat_state(HVAC_HEAT, action="heating"))
    await hass.async_block_till_done()
    assert coordinator.data.active_targets == frozenset({Target.AC})

    # The radiator is inhibited while the DHW charges, and it gets colder.
    hass.states.async_set(
        RADIATOR,
        HVAC_OFF,
        _thermostat_state(HVAC_OFF, guard={"is_inhibited": True}),
    )
    hass.states.async_set(OUTDOOR, "5.0", {"unit_of_measurement": "°C"})
    await hass.async_block_till_done()
    calls_mode.clear()
    await coordinator.async_recalculate()
    await hass.async_block_till_done()

    # The handover waits for the AC to idle, and nothing forces the radiator on.
    assert coordinator.data.handover_state.value == "pending"
    assert coordinator.data.pending_target is Target.RADIATOR
    assert coordinator.data.self_stopped[0].reason == "inhibit"
    assert [call.data for call in calls_mode if call.data.get("hvac_mode") == HVAC_HEAT] == []

    # The AC goes idle, the router stops it, and the handover completes with
    # the inhibited target selected but never switched on.
    hass.states.async_set(AC, HVAC_HEAT, _thermostat_state(HVAC_HEAT, action="idle"))
    await hass.async_block_till_done()
    await coordinator.async_evaluate()
    await hass.async_block_till_done()
    hass.states.async_set(AC, HVAC_OFF, _thermostat_state(HVAC_OFF))
    await hass.async_block_till_done()
    await coordinator.async_evaluate()
    await hass.async_block_till_done()

    assert coordinator.data.active_targets == frozenset({Target.RADIATOR})
    assert coordinator.data.self_stopped_targets == frozenset({Target.RADIATOR})
    assert [call.data for call in calls_mode if call.data.get("hvac_mode") == HVAC_HEAT] == []
    assert any(
        call.data.get("entity_id") == AC and call.data.get("hvac_mode") == HVAC_OFF
        for call in calls_mode
    )


async def test_woken_inactive_target_does_not_steal_the_route(hass, monkeypatch) -> None:
    """An inactive target that wakes up is reported, not adopted or interrupted."""
    from custom_components.climaterouter import coordinator as coordinator_module

    _entry, coordinator = await _setup(hass, outdoor=5.0, auto_resolve_simultaneous=True)
    calls_mode = async_mock_service(hass, "climate", "set_hvac_mode")
    async_mock_service(hass, "climate", "set_temperature")
    await _start_radiator_heating(hass, coordinator)
    calls_mode.clear()

    # Move past the settle window that follows the router's own writes.
    base = coordinator_module.dt_util.utcnow()
    clock = {"now": base + timedelta(seconds=30)}
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: clock["now"])

    # The AC VTherm auto-starts on its own while the radiator heats.
    hass.states.async_set(AC, HVAC_HEAT, _thermostat_state(HVAC_HEAT, action="heating"))
    await hass.async_block_till_done()
    await coordinator.async_evaluate()
    await hass.async_block_till_done()

    # The route stays, the radiator keeps heating, and nothing is cut mid-run.
    assert coordinator.data.active_targets == frozenset({Target.RADIATOR})
    assert calls_mode == []
    assert "both_targets_on" in {conflict.type for conflict in coordinator.data.conflicts}

    # Once the intruder is idle it is switched off and the route is untouched.
    hass.states.async_set(AC, HVAC_HEAT, _thermostat_state(HVAC_HEAT, action="idle"))
    await hass.async_block_till_done()
    await coordinator.async_evaluate()
    await hass.async_block_till_done()

    assert any(
        call.data.get("entity_id") == AC and call.data.get("hvac_mode") == HVAC_OFF
        for call in calls_mode
    )
    assert not any(
        call.data.get("entity_id") == RADIATOR and call.data.get("hvac_mode") == HVAC_OFF
        for call in calls_mode
    )
    assert coordinator.data.active_targets == frozenset({Target.RADIATOR})


async def test_window_guard_is_respected_even_in_manual_mode(hass) -> None:
    """Manual mode reasserts a bare off, but not a guarded window stop."""
    _entry, coordinator = await _setup(hass, outdoor=5.0)
    calls_mode = async_mock_service(hass, "climate", "set_hvac_mode")
    await _start_radiator_heating(hass, coordinator)
    await coordinator.async_enter_manual_mode(temperature=22, context=USER)
    await hass.async_block_till_done()
    calls_mode.clear()

    hass.states.async_set(
        RADIATOR,
        HVAC_OFF,
        _thermostat_state(HVAC_OFF, guard={"hvac_off_reason": "window"}),
    )
    await hass.async_block_till_done()
    await coordinator.async_evaluate()
    await hass.async_block_till_done()

    assert coordinator.data.manual_mode is not None
    assert coordinator.data.self_stopped[0].reason == "window"
    assert [call.data for call in calls_mode if call.data.get("hvac_mode") == HVAC_HEAT] == []
