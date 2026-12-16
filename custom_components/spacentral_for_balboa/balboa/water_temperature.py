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
#: While water flows past the sensor and it has already delivered readings
#: during this run, a reading missing for this long means the sensor failed.
SENSOR_FAULT_AFTER = 25.0
#: A pump that has just started delivers 0xFF for about a minute before the
#: controller trusts the reading (Balboa manuals; not yet captured). Without
#: this allowance every Ready-mode poll would briefly report a sensor fault.
FLOW_SETTLE = 120.0
#: Ready mode polls every 30 minutes, and the next valid reading follows about
#: a minute or two after the pump starts. 35 minutes covers one poll cycle;
#: within it the water cools by a few tenths of a degree at most.
MAX_READING_AGE = 35 * 60.0
#: Flow only counts towards a sensor fault while it is being watched. Status
#: frames arrive every 300 ms; a gap this long means the link is down, and
#: the client reports the spa unavailable after the same time.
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


def _water_flows(status: StatusUpdate) -> bool:
    """Whether water passes the temperature sensors.

    The sensors sit in the heater loop, which the circulation pump or, on spas
    without one, pump 1 drives. Jet pumps 2 to 6 usually bypass the heater, so
    running them must not count: the controller may still report 0xFF then,
    and counting them would raise a false sensor fault.
    """
    return status.circulation_pump or status.pumps[0] != 0


class WaterTemperatureTracker:
    """Remembers the last reading and decides what to show.

    Pure bookkeeping: the caller supplies the time, so every rule can be
    tested without waiting.
    """

    def __init__(self) -> None:
        self._reading: _Reading | None = None
        self._flow_since: float | None = None
        self._reading_during_flow = False
        self._sensor_fault = False
        self._observed_at: float | None = None

    def observe(self, status: StatusUpdate, now: float, wall: datetime) -> None:
        """Fold one status frame in."""
        self._observed_at = now
        if _water_flows(status):
            if self._flow_since is None:
                self._flow_since = now
                self._reading_during_flow = False
        else:
            self._flow_since = None
            self._reading_during_flow = False

        if status.current_temperature is not None:
            self._reading = _Reading(
                status.current_temperature, status.temperature_unit, now, wall
            )
            self._sensor_fault = False
            if self._flow_since is not None:
                self._reading_during_flow = True

    def reading_age(self, now: float) -> float | None:
        """Seconds since the last valid reading, for diagnostics."""
        return None if self._reading is None else now - self._reading.at

    def connection_restarted(self) -> None:
        """Forget the flow, which nobody observed while the link was down.

        Otherwise a pump running before and after an outage would count the
        outage as flow without readings and report a sensor fault the moment
        the first frame arrives. The reading itself is kept: its age keeps
        counting, so the time limit still applies.
        """
        self._flow_since = None
        self._reading_during_flow = False

    def evaluate(
        self, status: StatusUpdate | None, now: float
    ) -> WaterTemperature | None:
        """What to show at `now`, or None before the first reading ever.

        Called for every status frame and once a second besides, because the
        time limits run out while the frames themselves stay unchanged.
        """
        reading = self._reading
        if reading is None or status is None:
            return None

        last_value = _convert(reading.value, reading.unit, status.temperature_unit)
        age = now - reading.at

        flow_observed = (
            self._flow_since is not None
            and self._observed_at is not None
            and now - self._observed_at <= FLOW_OBSERVED_WITHIN
        )
        if not self._sensor_fault and flow_observed:
            assert self._flow_since is not None
            if self._reading_during_flow:
                self._sensor_fault = age > SENSOR_FAULT_AFTER
            else:
                self._sensor_fault = now - self._flow_since > FLOW_SETTLE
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
