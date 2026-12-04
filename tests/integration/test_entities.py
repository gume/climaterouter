"""Integration tests for the entity platforms."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from homeassistant.const import STATE_OFF
from homeassistant.core import Context
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.climaterouter.const import DOMAIN, VERSION
from custom_components.climaterouter.models import HVAC_HEAT, ROUTE_AC

RADIATOR = "climate.radiator"
AC = "climate.ac"
OUTDOOR = "sensor.outdoor"


def _entry_data(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "name": "Test Router",
        "radiator_entity_id": RADIATOR,
        "ac_entity_id": AC,
        "outdoor_sensor_entity_id": OUTDOOR,
        "startup_grace": 0,
        "settle_time": 0,
        "min_route_dwell": 0,
    }
    data.update(overrides)
    return data


def _set_entities(hass) -> None:
    hass.states.async_set(RADIATOR, STATE_OFF, {"hvac_modes": [HVAC_HEAT]})
    hass.states.async_set(AC, STATE_OFF, {"hvac_modes": [HVAC_HEAT, "cool"]})
    hass.states.async_set(OUTDOOR, "5.0", {"unit_of_measurement": "°C"})


async def _setup(hass, **data: Any):
    _set_entities(hass)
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


async def test_platforms_create_entities(hass) -> None:
    """Every always-on platform contributes entities for the entry."""
    entry, coordinator = await _setup(hass)

    registry = er.async_get(hass)
    entries = er.async_entries_for_config_entry(registry, entry.entry_id)
    domains = {item.domain for item in entries}

    assert domains == {
        "binary_sensor",
        "button",
        "climate",
        "select",
        "sensor",
        "switch",
    }
    assert coordinator.climate_entity_id is not None
    climate = hass.states.get(coordinator.climate_entity_id)
    assert climate is not None
    assert climate.state == STATE_OFF

    device = registry.async_get(coordinator.climate_entity_id)
    assert device is not None
    assert device.unique_id == f"{entry.entry_id}_climate"


async def test_climate_entity_tracks_device_info(hass) -> None:
    """The proxy entity is registered as a device with the integration version."""
    entry, coordinator = await _setup(hass)

    from homeassistant.helpers import device_registry as dr

    device_registry = dr.async_get(hass)
    devices = dr.async_entries_for_config_entry(device_registry, entry.entry_id)
    assert len(devices) == 1
    device = devices[0]

    assert device is not None
    assert device.name == "Test Router"
    assert device.sw_version == VERSION
    assert coordinator.climate_entity_id in {
        entity.entity_id for entity in er.async_entries_for_device(er.async_get(hass), device.id)
    }


async def test_climate_entity_is_optimistic_then_mirrors(hass, monkeypatch) -> None:
    """The proxy shows the command first, then the underlying target value."""
    from custom_components.climaterouter import climate as climate_module

    _entry, coordinator = await _setup(hass, settle_time=30)
    await coordinator.async_set_temperature(temperature=23, hvac_mode=HVAC_HEAT)
    await hass.async_block_till_done()

    state = hass.states.get(coordinator.climate_entity_id)
    assert state is not None
    assert state.state == HVAC_HEAT
    assert state.attributes["temperature"] == 23

    hass.states.async_set(
        RADIATOR,
        HVAC_HEAT,
        {
            "hvac_modes": [HVAC_HEAT],
            "hvac_action": "heating",
            "temperature": 21,
            "min_temp": 7,
            "max_temp": 35,
        },
    )
    await hass.async_block_till_done()
    await coordinator.async_recalculate()
    await hass.async_block_till_done()

    state = hass.states.get(coordinator.climate_entity_id)
    assert state.attributes["temperature"] == 23

    now = climate_module.dt_util.utcnow()
    monkeypatch.setattr(climate_module.dt_util, "utcnow", lambda: now + timedelta(seconds=31))
    await coordinator.async_recalculate()
    await hass.async_block_till_done()

    state = hass.states.get(coordinator.climate_entity_id)
    assert state.attributes["temperature"] == 21
    assert state.attributes["current_temperature"] is None


async def test_climate_entity_is_unavailable_without_targets(hass) -> None:
    """The proxy reports unavailable when both underlying targets are gone."""
    _entry, coordinator = await _setup(hass)
    hass.states.async_set(RADIATOR, "unavailable")
    hass.states.async_set(AC, "unavailable")

    await coordinator.async_recalculate()
    await hass.async_block_till_done()

    state = hass.states.get(coordinator.climate_entity_id)
    assert state is not None
    assert state.state == "unavailable"


async def test_select_button_and_switch_entities(hass) -> None:
    """The auxiliary entities drive the coordinator through HA services."""
    entry, coordinator = await _setup(hass)
    registry = er.async_get(hass)

    select_id = registry.async_get_entity_id("select", DOMAIN, f"{entry.entry_id}_route_override")
    assert select_id is not None
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": select_id, "option": ROUTE_AC},
        blocking=True,
    )
    assert coordinator.route_override == ROUTE_AC

    button_id = registry.async_get_entity_id(
        "button", DOMAIN, f"{entry.entry_id}_recalculate_route"
    )
    assert button_id is not None
    await hass.services.async_call("button", "press", {"entity_id": button_id}, blocking=True)
    await hass.async_block_till_done()

    await coordinator.async_set_temperature(temperature=20, hvac_mode=HVAC_HEAT)
    switch_id = registry.async_get_entity_id("switch", DOMAIN, f"{entry.entry_id}_manual_mode")
    assert switch_id is not None
    await hass.services.async_call("switch", "turn_on", {"entity_id": switch_id}, blocking=True)
    assert coordinator.data.manual_mode is not None

    await hass.services.async_call("switch", "turn_off", {"entity_id": switch_id}, blocking=True)
    assert coordinator.data.manual_mode is None


async def test_lock_entity_only_when_enabled(hass) -> None:
    """The UI lock platform is only set up when the feature is enabled."""
    entry, coordinator = await _setup(hass, lock_enabled=True)

    assert coordinator.lock_entity_id is not None
    lock = hass.states.get(coordinator.lock_entity_id)
    assert lock is not None
    assert lock.state == "unlocked"

    entries = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    assert "lock" in {item.domain for item in entries}


async def test_manual_timer_select_is_always_available_and_shows_off(hass) -> None:
    """The manual timer is a usable badge even when no countdown is running."""
    entry, coordinator = await _setup(hass)
    registry = er.async_get(hass)
    timer_id = registry.async_get_entity_id("select", DOMAIN, f"{entry.entry_id}_manual_timer")
    assert timer_id is not None

    state = hass.states.get(timer_id)
    assert state is not None
    assert state.state == "off"
    assert state.attributes["icon"] == "mdi:timer-off-outline"

    # Selecting ``off`` while manual mode is inactive is a harmless no-op.
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": timer_id, "option": "off"},
        blocking=True,
    )
    assert coordinator.data.manual_mode is None

    await coordinator.async_enter_manual_mode(temperature=22)
    await hass.async_block_till_done()
    state = hass.states.get(timer_id)
    assert state is not None
    assert state.state == "60"
    assert state.attributes["icon"] == "mdi:timer-outline"

    await coordinator.async_set_manual_timer(minutes=0, context=Context(user_id="user-1"))
    state = hass.states.get(timer_id)
    assert state is not None
    assert state.state == "off"
    assert state.attributes["icon"] == "mdi:timer-off-outline"


async def test_target_mismatch_detail_explains_off_target(hass) -> None:
    """The mismatch detail names a stale setpoint on the off target."""
    entry, coordinator = await _setup(hass, outdoor=5.0)
    registry = er.async_get(hass)
    mismatch_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_target_mismatch_detail"
    )
    assert mismatch_id is not None

    hass.states.async_set(
        RADIATOR,
        STATE_OFF,
        {
            "hvac_modes": [HVAC_HEAT],
            "temperature": 23,
            "preset_mode": "none",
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
            "temperature": 20.5,
            "preset_mode": "comfort",
            "min_temp": 16,
            "max_temp": 30,
        },
    )
    await hass.async_block_till_done()
    await coordinator.async_recalculate()
    await hass.async_block_till_done()

    mismatch = hass.states.get(mismatch_id)
    assert mismatch is not None
    assert mismatch.state.startswith("radiator off;")
    assert mismatch.attributes["radiator_hvac_mode"] == STATE_OFF
    assert mismatch.attributes["ac_hvac_mode"] == HVAC_HEAT
    assert mismatch.attributes["radiator_target_temperature"] == 23
    assert mismatch.attributes["ac_target_temperature"] == 20.5


async def test_conflict_and_target_mismatch_detail_sensors(hass, freezer) -> None:
    """The text sensors explain conflicts and target mismatches."""
    entry, coordinator = await _setup(hass, outdoor=5.0, conflict_policy="monitor")
    registry = er.async_get(hass)
    conflict_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_conflict_detail"
    )
    mismatch_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_target_mismatch_detail"
    )
    assert conflict_id is not None
    assert mismatch_id is not None

    conflict = hass.states.get(conflict_id)
    mismatch = hass.states.get(mismatch_id)
    assert conflict is not None and conflict.state == "none"
    assert mismatch is not None and mismatch.state == "none"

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
    hass.states.async_set(
        AC,
        HVAC_HEAT,
        {
            "hvac_modes": [HVAC_HEAT, "cool"],
            "hvac_action": "idle",
            "temperature": 18,
            "min_temp": 16,
            "max_temp": 30,
        },
    )
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=3))
    await coordinator.async_recalculate()
    await hass.async_block_till_done()

    conflict = hass.states.get(conflict_id)
    assert conflict is not None
    assert "setpoint" in conflict.state
    assert conflict.attributes["count"] >= 1
    assert conflict.attributes["conflicts"]

    mismatch = hass.states.get(mismatch_id)
    assert mismatch is not None
    assert "setpoint" in mismatch.state
    assert mismatch.attributes["reasons"]
    assert mismatch.attributes["radiator_target_temperature"] == 25
    assert mismatch.attributes["ac_target_temperature"] == 18


async def test_climate_exposes_the_ac_fan_modes(hass) -> None:
    """The proxy advertises fan modes from the AC target."""
    from homeassistant.components.climate import ClimateEntityFeature

    _entry, coordinator = await _setup(hass)
    hass.states.async_set(
        AC,
        STATE_OFF,
        {
            "hvac_modes": [HVAC_HEAT, "cool"],
            "fan_modes": ["low", "high"],
            "fan_mode": "low",
        },
    )
    await coordinator.async_recalculate()
    await hass.async_block_till_done()

    state = hass.states.get(coordinator.climate_entity_id)
    assert state is not None
    assert state.attributes["fan_modes"] == ["low", "high"]
    assert state.attributes["fan_mode"] == "low"
    assert state.attributes["supported_features"] & ClimateEntityFeature.FAN_MODE


async def test_remaining_sensors_report_zero_when_inactive(hass) -> None:
    """Inactive and expired countdowns read as zero, not unknown."""
    from homeassistant.util import dt as dt_util

    _entry, coordinator = await _setup(hass)
    remaining = hass.states.get("sensor.test_router_manual_remaining")
    boost = hass.states.get("sensor.test_router_boost_remaining")
    assert remaining is not None and remaining.state == "0"
    assert boost is not None and boost.state == "0"

    await coordinator.async_enter_manual_mode(
        temperature=22, duration_minutes=30, context=Context(user_id="user-1")
    )
    await hass.async_block_till_done()
    remaining = hass.states.get("sensor.test_router_manual_remaining")
    assert remaining is not None and remaining.state == "30"

    assert coordinator.data.manual_mode is not None
    coordinator.data.manual_mode.until = dt_util.utcnow() - timedelta(minutes=1)
    coordinator._publish()
    await hass.async_block_till_done()

    remaining = hass.states.get("sensor.test_router_manual_remaining")
    assert remaining is not None and remaining.state == "0"


async def test_internal_entities_use_the_diagnostic_and_config_sections(hass) -> None:
    """Verbose values are diagnostics; setup actions are configuration."""
    from homeassistant.const import EntityCategory

    entry, _coordinator = await _setup(hass)
    registry = er.async_get(hass)

    def category(domain: str, key: str) -> EntityCategory | None:
        entity_id = registry.async_get_entity_id(domain, DOMAIN, f"{entry.entry_id}_{key}")
        assert entity_id is not None
        entity = registry.async_get(entity_id)
        assert entity is not None
        return entity.entity_category

    for key in (
        "active_target",
        "pending_target",
        "route_reason",
        "conflict_detail",
        "target_mismatch_detail",
    ):
        assert category("sensor", key) is EntityCategory.DIAGNOSTIC

    assert category("sensor", "manual_remaining") is None
    assert category("sensor", "boost_remaining") is None
    assert category("select", "route_override") is EntityCategory.CONFIG
    assert category("select", "read_only_mode") is None
    assert category("select", "manual_timer") is EntityCategory.CONFIG
    assert category("button", "recalculate_route") is EntityCategory.CONFIG
    assert category("button", "clear_conflicts") is EntityCategory.CONFIG
    assert category("button", "force_handover") is None


async def test_climate_exposes_read_only_mode_and_off_preset(hass) -> None:
    """The proxy exposes the read-only level and the synthetic off preset."""
    _entry, coordinator = await _setup(hass, read_only_mode="soft")

    state = hass.states.get(coordinator.climate_entity_id)
    assert state is not None
    assert state.attributes["read_only_mode"] == "soft"
    assert state.attributes["effective_read_only"] == "soft"
    assert "off" in state.attributes["preset_modes"]

    select_id = hass.states.get("select.test_router_read_only_mode")
    assert select_id is not None
    assert select_id.state == "soft"
    assert select_id.attributes["options"] == ["off", "soft", "hard"]

    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": select_id.entity_id, "option": "hard"},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert coordinator.read_only_mode == "hard"
    assert hass.states.get(select_id.entity_id).state == "hard"


async def test_climate_hides_the_off_preset_when_disabled(hass) -> None:
    """The off preset leaves the preset list when its option is disabled."""
    _entry, coordinator = await _setup(hass, off_preset_enabled=False)

    state = hass.states.get(coordinator.climate_entity_id)
    assert state is not None
    assert "off" not in state.attributes["preset_modes"]


async def test_current_temperature_falls_back_to_the_underlying_sensors(hass) -> None:
    """The proxy reads the radiator sensor first, then the AC, otherwise nothing."""
    _entry, coordinator = await _setup(hass)

    state = hass.states.get(coordinator.climate_entity_id)
    assert state is not None
    # Neither target reports a measurement, so the proxy shows nothing.
    assert state.attributes.get("current_temperature") is None

    # An AC measurement alone is used while the radiator has none.
    hass.states.async_set(
        AC,
        STATE_OFF,
        {"hvac_modes": [HVAC_HEAT, "cool"], "current_temperature": 17.5},
    )
    await hass.async_block_till_done()
    state = hass.states.get(coordinator.climate_entity_id)
    assert state.attributes.get("current_temperature") == 17.5

    # The radiator wins as soon as it reports a measurement of its own.
    hass.states.async_set(
        RADIATOR,
        STATE_OFF,
        {"hvac_modes": [HVAC_HEAT], "current_temperature": 19.5},
    )
    await hass.async_block_till_done()
    state = hass.states.get(coordinator.climate_entity_id)
    assert state.attributes.get("current_temperature") == 19.5


async def test_problem_sensors_are_named_after_the_check(hass) -> None:
    """A problem sensor reads OK when off, so it names the check, not the fault."""
    entry, _coordinator = await _setup(hass)
    registry = er.async_get(hass)

    expected = {
        "conflict": "Conflict check",
        "outdoor_sensor_stale": "Outdoor sensor check",
        "target_mismatch": "Targets agree",
    }
    for key, name in expected.items():
        entity_id = registry.async_get_entity_id("binary_sensor", DOMAIN, f"{entry.entry_id}_{key}")
        assert entity_id is not None, key
        registered = registry.async_get(entity_id)
        assert registered is not None
        # The friendly name is the check, so the OK state reads as a pass. The
        # unique id is untouched, so an installed entry keeps the entity id it
        # already registered.
        assert registered.original_name == name
        assert registered.unique_id == f"{entry.entry_id}_{key}"
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.attributes["friendly_name"] == f"Test Router {name}"
        # Still a problem sensor, so off renders as "OK" — which is exactly why
        # the name has to describe the check.
        assert state.attributes["device_class"] == "problem"
        assert state.state == STATE_OFF
