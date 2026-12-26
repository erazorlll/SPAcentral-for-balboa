"""Which water temperature to show while the controller reports none.

The status broadcast carries either a reading or 0xFF ("unknown"); there is no
flag saying a value is old and no request that makes the controller measure.
A controller that only circulates on demand sends 0xFF between runs. In Ready
mode it starts the pump every 30 minutes and has a valid reading again after
about a minute of flow. In Rest mode and during HOLD it does not poll at all.

Showing nothing in those gaps breaks history graphs and automations. Showing
the last reading indefinitely would present a temperature that no longer
exists. So the last reading is kept only for as long as the water cannot have
drifted far from it, and only as long as nothing suggests the sensor itself
has failed.

How far the shown value drifts depends only on the time since the reading, not
on why the controller stopped measuring. Rest mode and HOLD therefore get the
same time limit as Ready mode.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from .const import TemperatureUnit, WaterTemperatureStatus
from .messages import StatusUpdate

__all__ = ["WaterTemperature", "WaterTemperatureTracker"]

#: A gap shorter than this is not reported as stale, so a controller that
#: drops the odd reading does not make the attribute flicker.
STALE_GRACE = 5.0
#: Once the flow has settled, a reading missing for this long means the sensor
#: failed.
SENSOR_FAULT_AFTER = 25.0
#: A pump that has just started delivers 0xFF for a minute or two before the
#: controller trusts the reading (Balboa manuals; not yet captured), so a
#: missing reading proves nothing until then. Three minutes leaves a margin:
#: a fault reported late is better than one at every Ready-mode poll.
FLOW_SETTLE = 180.0
#: Ready mode polls every 30 minutes, and the next valid reading follows about
#: a minute or two after the pump starts. 35 minutes covers one poll cycle;
#: within it the water cools by a few tenths of a degree at most.
MAX_READING_AGE = 35 * 60.0
#: Flow only counts towards a sensor fault while it is being watched. Status
#: frames arrive every 300 ms; after a gap this long nobody knows whether the
#: pump kept running, or whether the controller restarted.
FLOW_OBSERVED_WITHIN = 5.0


@dataclass(frozen=True, slots=True)
class WaterTemperature:
    """What to show for the water temperature, and why.

    `value` is what entities display; None means there is nothing trustworthy
    to show. `last_value` and `last_measured_at` describe the last valid
    reading. They are only set while `status` is not MEASURED: during normal
    operation they would change with every status frame, and every change is
    a state write in Home Assistant.
    """

    value: float | None
    status: WaterTemperatureStatus
    last_value: float | None = None
    last_measured_at: datetime | None = None

    @property
    def stale(self) -> bool:
        """Whether the shown value, if any, is not a current reading."""
        return self.status is not WaterTemperatureStatus.MEASURED


@dataclass(frozen=True, slots=True)
class _Reading:
    value: float
    unit: TemperatureUnit
    at: float  # monotonic, for ages: immune to clock changes
    measured_at: datetime  # wall clock, only for display


def _convert(value: float, source: TemperatureUnit, target: TemperatureUnit) -> float:
    if source is target:
        return value
    if source is TemperatureUnit.CELSIUS:
        return round(value * 9 / 5 + 32, 1)
    return round((value - 32) * 5 / 9, 1)


class WaterTemperatureTracker:
    """Remembers the last reading and decides what to show.

    Pure bookkeeping: the caller supplies the time, so every rule can be
    tested without waiting.
    """

    def __init__(self) -> None:
        self._reading: _Reading | None = None
        self._flow_since: float | None = None
        self._sensor_fault = False
        self._observed_at: float | None = None
        self._circulation_pump_seen = False

    def observe(
        self,
        status: StatusUpdate,
        now: float,
        wall: datetime,
        *,
        has_circulation_pump: bool | None = None,
    ) -> None:
        """Fold one status frame in.

        `has_circulation_pump` is what the controller's hardware descriptor
        says, None if it never sent one.
        """
        if (
            self._observed_at is not None
            and now - self._observed_at > FLOW_OBSERVED_WITHIN
        ):
            self._flow_since = None
        self._observed_at = now

        if not self._water_flows(status, has_circulation_pump):
            self._flow_since = None
        elif self._flow_since is None:
            self._flow_since = now

        if status.current_temperature is not None:
            self._reading = _Reading(
                status.current_temperature, status.temperature_unit, now, wall
            )
            self._sensor_fault = False

    def _water_flows(
        self, status: StatusUpdate, has_circulation_pump: bool | None
    ) -> bool:
        """Whether water certainly passes the temperature sensors.

        They sit in the heater loop. The circulation pump drives it; only on
        a spa known not to have one does pump 1. Every other pump, including
        pump 1 next to a circulation pump, may bypass the heater, and counting
        it would raise a false sensor fault. While priming, the loop is still
        filling and the controller does not measure.
        """
        if status.circulation_pump:
            self._circulation_pump_seen = True
        if status.priming:
            return False
        if has_circulation_pump is False and not self._circulation_pump_seen:
            return status.pumps[0] != 0
        return status.circulation_pump

    def reading_age(self, now: float) -> float | None:
        """Seconds since the last valid reading, for diagnostics."""
        return None if self._reading is None else now - self._reading.at

    def evaluate(
        self, status: StatusUpdate | None, now: float
    ) -> WaterTemperature | None:
        """What to show at `now`, or None while there is nothing to say yet.

        Called for every status frame and once a second besides, because the
        time limits run out while the frames themselves stay unchanged.
        """
        if status is None:
            return None
        reading = self._reading
        age = self.reading_age(now)

        if (
            self._flow_since is not None
            and self._observed_at is not None
            and now - self._observed_at <= FLOW_OBSERVED_WITHIN
            and now - self._flow_since > FLOW_SETTLE
            and (age is None or age > SENSOR_FAULT_AFTER)
        ):
            self._sensor_fault = True

        if reading is None or age is None:
            if self._sensor_fault:  # dead since before we started listening
                return WaterTemperature(None, WaterTemperatureStatus.SENSOR_FAULT)
            return None
        last_value = _convert(reading.value, reading.unit, status.temperature_unit)

        # A failure latches until the next valid reading: a value from before
        # the sensor stopped answering is not shown again once the pump stops.
        if self._sensor_fault:
            shown, kind = None, WaterTemperatureStatus.SENSOR_FAULT
        elif age > MAX_READING_AGE:
            shown, kind = None, WaterTemperatureStatus.EXPIRED
        elif age > STALE_GRACE:
            shown, kind = last_value, WaterTemperatureStatus.CACHED
        else:
            return WaterTemperature(last_value, WaterTemperatureStatus.MEASURED)
        return WaterTemperature(shown, kind, last_value, reading.measured_at)
