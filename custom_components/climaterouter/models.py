"""Domain models for ClimateRouter.

This module is intentionally free of Home Assistant imports so the routing
logic can be unit-tested without a running Home Assistant instance.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any

HVAC_OFF = "off"
HVAC_HEAT = "heat"
HVAC_COOL = "cool"

MODES = (HVAC_OFF, HVAC_HEAT, HVAC_COOL)

# A proxy preset that behaves like an off command. Schedulers that can only
# set presets (for example Chauffage) can use it to switch the proxy off.
PRESET_OFF = "off"

# Read-only levels for the underlying thermostats.
READ_ONLY_OFF = "off"
READ_ONLY_SOFT = "soft"
READ_ONLY_HARD = "hard"
READ_ONLY_MODES = (READ_ONLY_OFF, READ_ONLY_SOFT, READ_ONLY_HARD)

ROUTE_AUTO = "auto"
ROUTE_RADIATOR = "radiator"
ROUTE_AC = "ac"
ROUTE_BOTH = "both"

DEFAULT_AUTO_RELOCK_SEC = 30
AC_IDLE_BYPASS_PRESETS = ("frost", "eco", "comfort")
DEFAULT_AC_IDLE_BYPASS_PRESET = "frost"
DEFAULT_OFF_PRESET_ENABLED = True


class Target(str, Enum):  # noqa: UP042
    """One of the two underlying climate entities."""

    RADIATOR = "radiator"
    AC = "ac"

    @property
    def other(self) -> Target:
        """Return the opposite target."""
        return Target.AC if self is Target.RADIATOR else Target.RADIATOR


class SetpointKind(str, Enum):  # noqa: UP042
    """Which kind of setpoint the desired state carries."""

    PRESET = "preset"
    TEMPERATURE = "temperature"
    NONE = "none"


class HandoverState(str, Enum):  # noqa: UP042
    """State of the handover state machine."""

    OFF = "off"
    STEADY = "steady"
    PENDING = "pending"
    STOPPING_OLD = "stopping_old"
    STARTING_NEW = "starting_new"
    CONFLICT = "conflict"
    BOOST = "boost"


@dataclass(frozen=True)
class TargetCapability:
    """What a target can do right now."""

    available: bool = False
    hvac_modes: frozenset[str] = frozenset()
    preset_modes: frozenset[str] = frozenset()

    def can_handle(self, hvac_mode: str | None) -> bool:
        """Return whether the target supports the requested mode."""
        if hvac_mode in (None, HVAC_OFF):
            return True
        return hvac_mode in self.hvac_modes


@dataclass(frozen=True)
class UnderlyingState:
    """Snapshot of one underlying climate entity."""

    entity_id: str = ""
    available: bool = False
    hvac_mode: str | None = None
    hvac_action: str | None = None
    preset_mode: str | None = None
    fan_mode: str | None = None
    target_temperature: float | None = None
    current_temperature: float | None = None
    min_temp: float | None = None
    max_temp: float | None = None
    target_temp_step: float | None = None
    hvac_modes: tuple[str, ...] = ()
    preset_modes: tuple[str, ...] = ()
    fan_modes: tuple[str, ...] = ()
    last_updated: datetime | None = None
    guard: str | None = None
    timed_preset_active: bool = False

    @property
    def is_off(self) -> bool:
        """Return whether the entity is explicitly off."""
        return self.hvac_mode == HVAC_OFF

    @property
    def is_active(self) -> bool:
        """Return whether the target is actively heating or cooling.

        An unknown action is treated as active so a handover never interrupts
        a cycle whose state we cannot see.
        """
        if self.hvac_mode in (None, HVAC_OFF):
            return False
        return self.hvac_action in (None, "heating", "cooling")

    @property
    def capability(self) -> TargetCapability:
        """Build the capability object for this state."""
        return TargetCapability(
            available=self.available,
            hvac_modes=frozenset(self.hvac_modes),
            preset_modes=frozenset(self.preset_modes),
        )


@dataclass
class DesiredState:
    """The latest command received through the proxy."""

    hvac_mode: str | None = None
    setpoint_kind: SetpointKind = SetpointKind.NONE
    preset_mode: str | None = None
    target_temperature: float | None = None
    fan_mode: str | None = None
    swing_mode: str | None = None

    @property
    def is_empty(self) -> bool:
        """Return whether no command has been received yet."""
        return self.hvac_mode is None and self.setpoint_kind == SetpointKind.NONE

    def copy(self) -> DesiredState:
        """Return an independent copy of this desired state."""
        return DesiredState(
            hvac_mode=self.hvac_mode,
            setpoint_kind=self.setpoint_kind,
            preset_mode=self.preset_mode,
            target_temperature=self.target_temperature,
            fan_mode=self.fan_mode,
            swing_mode=self.swing_mode,
        )

    def with_manual_mode(self, manual: ManualMode | None) -> DesiredState:
        """Return the effective desired state under a manual mode.

        Manual mode is proxy-owned: its desired state wins over the schedule
        baseline regardless of whether the timer is bounded or infinite.
        """
        if manual is None:
            return self.copy()
        return manual.desired.copy()

    def to_dict(self) -> dict[str, Any]:
        """Serialize for the store."""
        return {
            "hvac_mode": self.hvac_mode,
            "setpoint_kind": self.setpoint_kind.value,
            "preset_mode": self.preset_mode,
            "target_temperature": self.target_temperature,
            "fan_mode": self.fan_mode,
            "swing_mode": self.swing_mode,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DesiredState:
        """Deserialize from the store."""
        kind = data.get("setpoint_kind", SetpointKind.NONE.value)
        try:
            setpoint_kind = SetpointKind(kind)
        except ValueError:
            setpoint_kind = SetpointKind.NONE
        return cls(
            hvac_mode=data.get("hvac_mode"),
            setpoint_kind=setpoint_kind,
            preset_mode=data.get("preset_mode"),
            target_temperature=data.get("target_temperature"),
            fan_mode=data.get("fan_mode"),
            swing_mode=data.get("swing_mode"),
        )


@dataclass
class ManualMode:
    """A proxy-owned manual mode with an optional countdown.

    ``until`` is ``None`` when the timer is switched off (infinite manual
    mode). ``desired`` is the state the proxy should apply while manual mode
    is active; ``baseline`` keeps the last schedule command so the proxy can
    return to it when manual mode ends.
    """

    desired: DesiredState
    started_at: datetime
    until: datetime | None = None
    baseline: DesiredState = field(default_factory=DesiredState)
    timer_minutes: int | None = None

    @property
    def has_deadline(self) -> bool:
        """Return whether a countdown is active."""
        return self.until is not None

    def is_expired(self, now: datetime) -> bool:
        """Return whether the absolute deadline has passed."""
        return self.until is not None and now >= self.until

    def remaining_minutes(self, now: datetime) -> int | None:
        """Return the whole minutes left, or ``None`` for an infinite timer."""
        if self.until is None:
            return None
        seconds = (self.until - now).total_seconds()
        if seconds <= 0:
            return 0
        return int((seconds + 59.9) // 60)

    def to_dict(self) -> dict[str, Any]:
        """Serialize for the store."""
        return {
            "desired": self.desired.to_dict(),
            "until": self.until.isoformat() if self.until else None,
            "started_at": self.started_at.isoformat(),
            "baseline": self.baseline.to_dict(),
            "timer_minutes": self.timer_minutes,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ManualMode | None:
        """Deserialize manual mode, tolerating bad data and old overrides."""
        try:
            started_at = datetime.fromisoformat(str(data["started_at"]))
        except (KeyError, TypeError, ValueError):
            return None
        if started_at.tzinfo is None:
            return None

        until: datetime | None = None
        raw_until = data.get("until")
        if raw_until is not None:
            try:
                parsed_until = datetime.fromisoformat(str(raw_until))
            except (TypeError, ValueError):
                return None
            if parsed_until.tzinfo is None:
                return None
            until = parsed_until

        baseline_data = data.get("baseline")
        baseline = (
            DesiredState.from_dict(baseline_data)
            if isinstance(baseline_data, dict)
            else DesiredState()
        )
        desired_data = data.get("desired")
        if isinstance(desired_data, dict):
            desired = DesiredState.from_dict(desired_data)
        else:
            # Migrate a 0.7.x bounded override: ``kind`` + ``value``.
            desired = baseline.copy()
            kind = data.get("kind")
            value = data.get("value")
            if kind == "temperature" and value is not None:
                desired.setpoint_kind = SetpointKind.TEMPERATURE
                desired.target_temperature = float(value)
                desired.preset_mode = None
            elif kind == "preset":
                desired.setpoint_kind = SetpointKind.PRESET
                desired.preset_mode = str(value)
                desired.target_temperature = None
            elif kind == "hvac_mode":
                desired.hvac_mode = str(value)
            else:
                return None

        if "timer_minutes" in data:
            raw_timer = data.get("timer_minutes")
            timer_minutes = (
                int(raw_timer)
                if isinstance(raw_timer, (int, float)) and int(raw_timer) > 0
                else None
            )
        elif until is not None:
            timer_minutes = max(
                1,
                round((until - started_at).total_seconds() / 60),
            )
        else:
            timer_minutes = None

        return cls(
            desired=desired,
            started_at=started_at,
            until=until,
            baseline=baseline,
            timer_minutes=timer_minutes,
        )


@dataclass(frozen=True)
class BoostState:
    """A bounded period with both targets active."""

    until: datetime
    started_at: datetime
    targets: frozenset[Target] = field(default_factory=lambda: frozenset(Target))

    def is_expired(self, now: datetime) -> bool:
        """Return whether the absolute deadline has passed."""
        return now >= self.until

    def remaining_minutes(self, now: datetime) -> int:
        """Return the whole minutes left, rounded up for a useful countdown."""
        seconds = (self.until - now).total_seconds()
        if seconds <= 0:
            return 0
        return int((seconds + 59.9) // 60)

    def to_dict(self) -> dict[str, Any]:
        """Serialize for the store."""
        return {
            "until": self.until.isoformat(),
            "started_at": self.started_at.isoformat(),
            "targets": sorted(target.value for target in self.targets),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BoostState | None:
        """Deserialize a boost from the store, tolerating bad data."""
        try:
            until = datetime.fromisoformat(str(data["until"]))
            started_at = datetime.fromisoformat(str(data["started_at"]))
        except (KeyError, TypeError, ValueError):
            return None
        if until.tzinfo is None or started_at.tzinfo is None:
            return None

        raw_targets = data.get("targets") or [target.value for target in Target]
        targets = frozenset(
            Target(value) for value in raw_targets if value in {target.value for target in Target}
        )
        return cls(
            until=until,
            started_at=started_at,
            targets=targets or frozenset(Target),
        )


@dataclass(frozen=True)
class SelfStop:
    """A target the router wants that switched itself off.

    VTherm stops a climate on its own: auto start/stop when the room is warm
    enough, window detection, inhibition while the DHW charges, safety or
    overpowering. Such a stop is not the router's decision, so the route and
    the active target are kept and the router waits for the target to come
    back instead of forcing a mode onto it. ``reason`` is the guard VTherm
    reported, or ``off`` when it only reports the off mode.
    """

    target: Target
    reason: str = "off"
    since: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize for the store, diagnostics, and attributes."""
        return {
            "target": self.target.value,
            "reason": self.reason,
            "since": self.since.isoformat() if self.since else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SelfStop | None:
        """Deserialize a self stop, tolerating bad data."""
        raw_target = data.get("target")
        if raw_target not in {candidate.value for candidate in Target}:
            return None
        since: datetime | None = None
        raw_since = data.get("since")
        if isinstance(raw_since, str):
            try:
                parsed = datetime.fromisoformat(raw_since)
            except ValueError:
                parsed = None
            if parsed is not None and parsed.tzinfo is not None:
                since = parsed
        reason = data.get("reason")
        return cls(
            target=Target(raw_target),
            reason=str(reason) if reason else "off",
            since=since,
        )


@dataclass(frozen=True)
class Conflict:
    """One detected divergence from the expected state."""

    key: str
    type: str
    target: Target | None
    expected: Any
    actual: Any
    first_seen: datetime
    last_seen: datetime
    source_guess: str = ""
    resolved: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize for events, attributes, and diagnostics."""
        return {
            "key": self.key,
            "type": self.type,
            "target": self.target.value if self.target else None,
            "expected": self.expected,
            "actual": self.actual,
            "first_seen": self.first_seen.isoformat(),
            "last_seen": self.last_seen.isoformat(),
            "source_guess": self.source_guess,
            "resolved": self.resolved,
        }


@dataclass(frozen=True)
class RouterSnapshot:
    """Immutable view of the router, consumed by entities."""

    ready: bool = False
    available: bool = True
    active_targets: frozenset[Target] = frozenset()
    pending_target: Target | None = None
    route_target: Target | None = None
    route_reason: str = "off"
    handover_state: HandoverState = HandoverState.OFF
    desired: DesiredState = field(default_factory=DesiredState)
    manual_mode: ManualMode | None = None
    boost_until: datetime | None = None
    boost_targets: frozenset[Target] = frozenset()
    conflicts: tuple[Conflict, ...] = ()
    conflict_count: int = 0
    outdoor_temperature: float | None = None
    outdoor_stale: bool = True
    route_override: str = ROUTE_AUTO
    last_handover: datetime | None = None
    last_command: datetime | None = None
    lock_enabled: bool = False
    locked: bool = False
    lock_has_code: bool = False
    auto_relock_sec: int = DEFAULT_AUTO_RELOCK_SEC
    read_only_mode: str = READ_ONLY_OFF
    configured_targets: frozenset[Target] = frozenset()
    targets: dict[Target, UnderlyingState] = field(default_factory=dict)
    hvac_modes: tuple[str, ...] = (HVAC_OFF, HVAC_HEAT)
    preset_modes: tuple[str, ...] = ("none", PRESET_OFF)
    off_preset_active: bool = False
    self_stopped: tuple[SelfStop, ...] = ()
    fan_modes: tuple[str, ...] = ()
    min_temp: float = 7.0
    max_temp: float = 35.0
    target_temp_step: float = 0.5

    @property
    def active_target(self) -> Target | None:
        """Return the single active target, if exactly one is active."""
        if len(self.active_targets) == 1:
            return next(iter(self.active_targets))
        return None

    @property
    def active_label(self) -> str:
        """Return a human readable active target label."""
        if len(self.active_targets) > 1:
            return ROUTE_BOTH
        if self.active_targets:
            return next(iter(self.active_targets)).value
        return "none"

    @property
    def self_stopped_targets(self) -> frozenset[Target]:
        """Return the targets that switched themselves off."""
        return frozenset(stop.target for stop in self.self_stopped)

    def self_stop(self, target: Target | None) -> SelfStop | None:
        """Return the self stop of one target, if it has one."""
        for stop in self.self_stopped:
            if stop.target is target:
                return stop
        return None

    @property
    def active_self_stop(self) -> SelfStop | None:
        """Return the self stop of a currently driven target, if any."""
        for stop in self.self_stopped:
            if stop.target in self.active_targets:
                return stop
        return None

    @property
    def manual_active(self) -> bool:
        """Return whether proxy-owned manual mode is active."""
        return self.manual_mode is not None

    @property
    def effective_read_only(self) -> str:
        """Return the read-only level that applies right now."""
        if self.manual_mode is not None:
            return READ_ONLY_OFF
        return self.read_only_mode

    @property
    def soft_read_only(self) -> bool:
        """Return whether writes are suppressed but commands are displayed."""
        return self.effective_read_only == READ_ONLY_SOFT

    @property
    def hard_read_only(self) -> bool:
        """Return whether the proxy is a frozen mirror of the targets."""
        return self.effective_read_only == READ_ONLY_HARD

    @property
    def manual_until(self) -> datetime | None:
        """Return the manual-mode deadline, or ``None`` for infinite mode."""
        return self.manual_mode.until if self.manual_mode is not None else None

    @property
    def manual_timer_minutes(self) -> int | None:
        """Return the selected manual timer length, or ``None`` when off."""
        return self.manual_mode.timer_minutes if self.manual_mode is not None else None

    def target_mismatch_reasons(self, tolerance: float = 0.2) -> tuple[str, ...]:
        """Describe how the two underlying targets differ from each other.

        This is a diagnostic comparison between the radiator and the AC. It
        is not the desired-vs-actual conflict detector, which is exposed by
        the conflict entities.
        """
        radiator = self.targets.get(Target.RADIATOR)
        ac = self.targets.get(Target.AC)
        if radiator is None or ac is None:
            return ()
        if self.configured_targets and len(self.configured_targets) < 2:
            # A single-thermostat router has nothing to compare.
            return ()

        reasons: list[str] = []
        if (
            radiator.target_temperature is not None
            and ac.target_temperature is not None
            and abs(radiator.target_temperature - ac.target_temperature) > tolerance
        ):
            reasons.append(f"setpoint {radiator.target_temperature:g} vs {ac.target_temperature:g}")
        if radiator.preset_mode and ac.preset_mode and radiator.preset_mode != ac.preset_mode:
            reasons.append(f"preset {radiator.preset_mode} vs {ac.preset_mode}")
        return tuple(reasons)

    @property
    def schedule_locked(self) -> bool:
        """Return whether manual mode currently blocks schedule commands."""
        return self.manual_mode is not None


@dataclass(frozen=True)
class RouteDecision:
    """Result of the pure routing function."""

    targets: frozenset[Target]
    reason: str


@dataclass(frozen=True)
class RouteInputs:
    """All inputs needed by :func:`choose_route`."""

    hvac_mode: str | None
    route_override: str = ROUTE_AUTO
    outdoor_temperature: float | None = None
    outdoor_fresh: bool = True
    current_target: Target | None = None
    capabilities: dict[Target, TargetCapability] = field(default_factory=dict)
    cold_threshold: float = 7.0
    mild_threshold: float = 9.0
    fallback_on_unavailable: bool = True
    boost_active: bool = False
    single_target: Target | None = None


DEFAULT_COLD_THRESHOLD = 7.0
DEFAULT_MILD_THRESHOLD = 9.0
DEFAULT_MIN_ROUTE_DWELL = 600
DEFAULT_HANDOVER_IDLE_CONFIRM = 30
DEFAULT_OFF_CONFIRM_TIMEOUT = 30
DEFAULT_STARTUP_GRACE = 10
DEFAULT_SETTLE_TIME = 10
DEFAULT_CONFLICT_POLICY = "monitor"
DEFAULT_OUTDOOR_STALE_AFTER = 3600
DEFAULT_MANUAL_MINUTES = 60
DEFAULT_MAX_MANUAL_MINUTES = 1440
DEFAULT_BOOST_MINUTES = 30
DEFAULT_MAX_BOOST_MINUTES = 180
DEFAULT_TEMPERATURE_TOLERANCE = 0.2


@dataclass(frozen=True)
class RouterConfig:
    """Validated configuration for one router entry."""

    name: str = "ClimateRouter"
    radiator_entity_id: str = ""
    ac_entity_id: str = ""
    outdoor_sensor_entity_id: str = ""
    cold_threshold: float = DEFAULT_COLD_THRESHOLD
    mild_threshold: float = DEFAULT_MILD_THRESHOLD
    min_route_dwell: int = DEFAULT_MIN_ROUTE_DWELL
    handover_idle_confirm: int = DEFAULT_HANDOVER_IDLE_CONFIRM
    off_confirm_timeout: int = DEFAULT_OFF_CONFIRM_TIMEOUT
    startup_grace: int = DEFAULT_STARTUP_GRACE
    settle_time: int = DEFAULT_SETTLE_TIME
    conflict_policy: str = DEFAULT_CONFLICT_POLICY
    auto_resolve_idle_targets: bool = True
    auto_resolve_simultaneous: bool = False
    fallback_on_unavailable: bool = True
    outdoor_stale_after: int = DEFAULT_OUTDOOR_STALE_AFTER
    default_manual_minutes: int = DEFAULT_MANUAL_MINUTES
    max_manual_minutes: int = DEFAULT_MAX_MANUAL_MINUTES
    temperature_tolerance: float = DEFAULT_TEMPERATURE_TOLERANCE
    boost_enabled: bool = False
    lock_enabled: bool = False
    lock_code: str = ""
    auto_relock_sec: int = DEFAULT_AUTO_RELOCK_SEC
    expose_vtherm_identity: bool = False
    velair_enabled: bool = False
    ac_idle_bypass_enabled: bool = False
    ac_idle_bypass_entity_id: str = ""
    ac_idle_bypass_preset: str = DEFAULT_AC_IDLE_BYPASS_PRESET
    read_only_mode: str = READ_ONLY_OFF
    scheduler_pause_switch_entity_id: str = ""
    scheduler_pause_switch_invert: bool = False
    off_preset_enabled: bool = DEFAULT_OFF_PRESET_ENABLED

    @property
    def configured_targets(self) -> frozenset[Target]:
        """Return the underlying thermostats that are configured."""
        targets: set[Target] = set()
        if self.radiator_entity_id:
            targets.add(Target.RADIATOR)
        if self.ac_entity_id:
            targets.add(Target.AC)
        return frozenset(targets)

    @property
    def single_target(self) -> Target | None:
        """Return the only configured target, or ``None`` with two targets."""
        configured = self.configured_targets
        if len(configured) == 1:
            return next(iter(configured))
        return None

    @classmethod
    def from_mapping(cls, data: dict[str, Any]) -> RouterConfig:
        """Build a config from entry data merged with options."""

        def _float(key: str, default: float) -> float:
            try:
                return float(data.get(key, default))
            except (TypeError, ValueError):
                return default

        def _int(key: str, default: int) -> int:
            try:
                return int(data.get(key, default))
            except (TypeError, ValueError):
                return default

        def _bool(key: str, default: bool) -> bool:
            value = data.get(key, default)
            if isinstance(value, str):
                return value.lower() in ("1", "true", "yes", "on")
            return bool(value)

        def _choice(key: str, options: tuple[str, ...], default: str) -> str:
            value = str(data.get(key, default))
            return value if value in options else default

        return cls(
            name=str(data.get("name") or "ClimateRouter"),
            radiator_entity_id=str(data.get("radiator_entity_id") or ""),
            ac_entity_id=str(data.get("ac_entity_id") or ""),
            outdoor_sensor_entity_id=str(data.get("outdoor_sensor_entity_id") or ""),
            cold_threshold=_float("cold_threshold", DEFAULT_COLD_THRESHOLD),
            mild_threshold=_float("mild_threshold", DEFAULT_MILD_THRESHOLD),
            min_route_dwell=_int("min_route_dwell", DEFAULT_MIN_ROUTE_DWELL),
            handover_idle_confirm=_int("handover_idle_confirm", DEFAULT_HANDOVER_IDLE_CONFIRM),
            off_confirm_timeout=_int("off_confirm_timeout", DEFAULT_OFF_CONFIRM_TIMEOUT),
            startup_grace=_int("startup_grace", DEFAULT_STARTUP_GRACE),
            settle_time=_int("settle_time", DEFAULT_SETTLE_TIME),
            conflict_policy=str(data.get("conflict_policy", DEFAULT_CONFLICT_POLICY)),
            auto_resolve_idle_targets=_bool("auto_resolve_idle_targets", True),
            auto_resolve_simultaneous=_bool("auto_resolve_simultaneous", False),
            fallback_on_unavailable=_bool("fallback_on_unavailable", True),
            outdoor_stale_after=_int("outdoor_stale_after", DEFAULT_OUTDOOR_STALE_AFTER),
            default_manual_minutes=_int(
                "default_manual_minutes",
                _int("default_override_minutes", DEFAULT_MANUAL_MINUTES),
            ),
            max_manual_minutes=_int(
                "max_manual_minutes",
                _int("max_override_minutes", DEFAULT_MAX_MANUAL_MINUTES),
            ),
            temperature_tolerance=_float("temperature_tolerance", DEFAULT_TEMPERATURE_TOLERANCE),
            boost_enabled=_bool("boost_enabled", False),
            lock_enabled=_bool("lock_enabled", False),
            lock_code=str(data.get("lock_code") or ""),
            auto_relock_sec=_int("auto_relock_sec", DEFAULT_AUTO_RELOCK_SEC),
            expose_vtherm_identity=_bool("expose_vtherm_identity", False),
            velair_enabled=_bool("velair_enabled", False),
            ac_idle_bypass_enabled=_bool("ac_idle_bypass_enabled", False),
            ac_idle_bypass_entity_id=str(data.get("ac_idle_bypass_entity_id") or ""),
            ac_idle_bypass_preset=(
                str(data.get("ac_idle_bypass_preset"))
                if str(data.get("ac_idle_bypass_preset")) in AC_IDLE_BYPASS_PRESETS
                else DEFAULT_AC_IDLE_BYPASS_PRESET
            ),
            read_only_mode=_choice("read_only_mode", READ_ONLY_MODES, READ_ONLY_OFF),
            scheduler_pause_switch_entity_id=str(
                data.get("scheduler_pause_switch_entity_id") or ""
            ),
            scheduler_pause_switch_invert=_bool("scheduler_pause_switch_invert", False),
            off_preset_enabled=_bool("off_preset_enabled", DEFAULT_OFF_PRESET_ENABLED),
        )


def lock_blocks_context(
    *,
    enabled: bool,
    locked: bool,
    user_id: str | None,
) -> bool:
    """Return whether the proxy UI lock (Lock A) blocks this command.

    Lock A is an accidental-touch lock: it only rejects user-initiated
    commands and never blocks schedule/automation traffic.
    """
    if not (enabled and locked):
        return False
    return user_id is not None
