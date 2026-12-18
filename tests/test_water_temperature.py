"""What the water temperature shows while the controller reports none.

The tracker takes the time from its caller, so every rule is tested against
explicit timestamps instead of waiting. None of this behaviour occurs in the
recorded captures -- their circulation pump runs throughout and every frame
carries a reading -- so the frames here are the captured one with the reading
and the flow changed.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from balboa import client as client_module
from balboa import water_temperature as module
from balboa.const import HeatMode, TemperatureUnit, WaterTemperatureStatus
from balboa.framing import build_frame
from balboa.messages import (
    ControlConfiguration,
    ControlConfiguration2,
    StatusUpdate,
    parse_frame,
)
from balboa.water_temperature import (
    FLOW_SETTLE,
    MAX_READING_AGE,
    SENSOR_FAULT_AFTER,
    STALE_GRACE,
    WaterTemperature,
    WaterTemperatureTracker,
)

from tests.test_client import _connected_client, _frames_of

MEASURED = WaterTemperatureStatus.MEASURED
CACHED = WaterTemperatureStatus.CACHED
EXPIRED = WaterTemperatureStatus.EXPIRED
SENSOR_FAULT = WaterTemperatureStatus.SENSOR_FAULT

START = datetime(2026, 12, 16, 14, 3, tzinfo=UTC)


def _status(
    temperature: float | None,
    *,
    circulation: bool = False,
    pumps: tuple[int, ...] = (0, 0, 0, 0, 0, 0),
    unit: TemperatureUnit = TemperatureUnit.CELSIUS,
    heat_mode: HeatMode = HeatMode.READY,
) -> StatusUpdate:
    frame = _frames_of("ew11_idle", (StatusUpdate,), 1)[0]
    status = parse_frame(frame)
    assert isinstance(status, StatusUpdate)
    return replace(
        status,
        current_temperature=temperature,
        circulation_pump=circulation,
        pumps=pumps,
        temperature_unit=unit,
        heat_mode=heat_mode,
    )


class Spa:
    """A tracker plus the frame it last saw, driven by explicit seconds."""

    def __init__(self) -> None:
        self.tracker = WaterTemperatureTracker()
        self.status: StatusUpdate | None = None

    def frame(self, at: float, status: StatusUpdate) -> Spa:
        self.status = status
        self.tracker.observe(status, at, START + timedelta(seconds=at))
        return self

    def frames(self, start: float, end: float, status: StatusUpdate) -> Spa:
        """The same frame once a second, as a live bus would repeat it."""
        at = start
        while at <= end:
            self.frame(at, status)
            at += 1.0
        return self

    def shown(self, at: float) -> WaterTemperature:
        shown = self.tracker.evaluate(self.status, at)
        assert shown is not None
        return shown


def test_nothing_is_shown_before_the_first_reading() -> None:
    spa = Spa().frame(0, _status(None, circulation=True))
    assert spa.tracker.evaluate(spa.status, 0) is None
    assert spa.tracker.evaluate(spa.status, FLOW_SETTLE + 1) is None


def test_a_reading_is_shown_as_measured() -> None:
    shown = Spa().frame(0, _status(33.5, circulation=True)).shown(0)
    assert shown is not None
    assert shown.value == 33.5
    assert shown.status is MEASURED
    assert not shown.stale
    # Only set while the value is not current: they would change every frame.
    assert shown.last_value is None
    assert shown.last_measured_at is None


def test_short_gaps_do_not_count_as_stale() -> None:
    """A controller dropping the odd reading must not make the flag flicker."""
    spa = Spa().frame(0, _status(33.5)).frame(1, _status(None))
    assert spa.shown(STALE_GRACE).status is MEASURED
    assert spa.shown(STALE_GRACE).value == 33.5


def test_the_last_reading_is_kept_while_the_pump_is_off() -> None:
    spa = Spa().frame(0, _status(33.5, circulation=True)).frame(1, _status(None))
    shown = spa.shown(600)
    assert shown.value == 33.5
    assert shown.status is CACHED
    assert shown.stale
    assert shown.last_value == 33.5
    assert shown.last_measured_at == START


def test_the_last_reading_expires_after_the_time_limit() -> None:
    spa = Spa().frame(0, _status(33.5, circulation=True)).frame(1, _status(None))
    assert spa.shown(MAX_READING_AGE).status is CACHED

    shown = spa.shown(MAX_READING_AGE + 1)
    assert shown.value is None
    assert shown.status is EXPIRED
    # Still there, so the user sees what the last reading was and when.
    assert shown.last_value == 33.5
    assert shown.last_measured_at == START


@pytest.mark.parametrize("heat_mode", list(HeatMode))
def test_the_time_limit_is_the_same_in_every_heat_mode(heat_mode: HeatMode) -> None:
    """The water drifts with time, not with the mode that stopped the polling."""
    spa = Spa().frame(0, _status(33.5, heat_mode=heat_mode))
    assert spa.shown(MAX_READING_AGE + 1).status is EXPIRED


def test_a_new_reading_makes_the_value_current_again() -> None:
    spa = Spa().frame(0, _status(33.5)).frame(1, _status(None))
    assert spa.shown(MAX_READING_AGE + 1).status is EXPIRED

    spa.frame(MAX_READING_AGE + 2, _status(34.0, circulation=True))
    shown = spa.shown(MAX_READING_AGE + 2)
    assert shown.value == 34.0
    assert shown.status is MEASURED


def test_a_starting_pump_gets_time_to_deliver_a_reading() -> None:
    """The next poll must not flash a sensor fault before the reading comes."""
    spa = Spa().frame(0, _status(33.5)).frame(1, _status(None))
    poll = 1800.0
    spa.frames(poll, poll + FLOW_SETTLE, _status(None, circulation=True))
    assert spa.shown(poll + FLOW_SETTLE).status is CACHED

    spa.frame(poll + 70, _status(33.0, circulation=True))
    assert spa.shown(poll + 70).status is MEASURED


def test_flow_without_any_reading_is_a_sensor_fault() -> None:
    end = 10 + FLOW_SETTLE + 1
    spa = Spa().frame(0, _status(33.5)).frames(10, end, _status(None, circulation=True))
    shown = spa.shown(end)
    assert shown.value is None
    assert shown.status is SENSOR_FAULT
    assert shown.last_value == 33.5


def test_readings_stopping_during_flow_are_a_sensor_fault() -> None:
    spa = Spa().frame(0, _status(33.5, circulation=True))
    spa.frames(1, SENSOR_FAULT_AFTER, _status(None, circulation=True))
    assert spa.shown(SENSOR_FAULT_AFTER).status is CACHED
    spa.frame(SENSOR_FAULT_AFTER + 1, _status(None, circulation=True))
    assert spa.shown(SENSOR_FAULT_AFTER + 1).status is SENSOR_FAULT


def test_a_sensor_fault_lasts_until_the_next_reading() -> None:
    """The value from before the failure is not shown again once flow stops."""
    spa = Spa().frame(0, _status(33.5, circulation=True))
    spa.frames(1, SENSOR_FAULT_AFTER + 1, _status(None, circulation=True))
    assert spa.shown(SENSOR_FAULT_AFTER + 1).status is SENSOR_FAULT

    spa.frame(SENSOR_FAULT_AFTER + 2, _status(None))
    assert spa.shown(SENSOR_FAULT_AFTER + 2).status is SENSOR_FAULT

    spa.frame(60, _status(33.0, circulation=True))
    assert spa.shown(60).status is MEASURED


def test_pump_1_counts_as_flow_on_a_spa_without_circulation_pump() -> None:
    end = 10 + FLOW_SETTLE + 1
    spa = Spa().frame(0, _status(33.5))
    spa.frames(10, end, _status(None, pumps=(2, 0, 0, 0, 0, 0)))
    assert spa.shown(end).status is SENSOR_FAULT


def test_jet_pumps_do_not_count_as_flow() -> None:
    """They usually bypass the heater loop, where the sensors sit."""
    end = 10 + FLOW_SETTLE + 1
    spa = Spa().frame(0, _status(33.5))
    spa.frames(10, end, _status(None, pumps=(0, 2, 2, 0, 0, 0)))
    assert spa.shown(end).status is CACHED


def test_flow_from_before_a_reconnect_is_forgotten() -> None:
    """Otherwise the outage would count as flow without readings."""
    spa = Spa().frame(0, _status(33.5, circulation=True))
    spa.tracker.connection_restarted()
    spa.frame(60, _status(None, circulation=True))
    assert spa.shown(60).status is CACHED


def test_an_outage_during_flow_is_not_a_sensor_fault() -> None:
    """The watchdog keeps evaluating while no frames arrive at all."""
    spa = Spa().frame(0, _status(33.5, circulation=True))
    assert spa.shown(SENSOR_FAULT_AFTER + 60).status is CACHED

    spa.tracker.connection_restarted()
    spa.frame(SENSOR_FAULT_AFTER + 61, _status(None))
    assert spa.shown(SENSOR_FAULT_AFTER + 61).status is CACHED


def test_the_age_keeps_counting_across_a_reconnect() -> None:
    spa = Spa().frame(0, _status(33.5))
    spa.tracker.connection_restarted()
    spa.frame(MAX_READING_AGE + 1, _status(None))
    assert spa.shown(MAX_READING_AGE + 1).status is EXPIRED


@pytest.mark.parametrize(
    ("source_unit", "reading", "new_unit", "converted"),
    [
        (TemperatureUnit.CELSIUS, 33.5, TemperatureUnit.FAHRENHEIT, 92.3),
        (TemperatureUnit.FAHRENHEIT, 92.0, TemperatureUnit.CELSIUS, 33.3),
    ],
)
def test_the_last_reading_follows_a_unit_change(
    source_unit: TemperatureUnit,
    reading: float,
    new_unit: TemperatureUnit,
    converted: float,
) -> None:
    spa = Spa().frame(0, _status(reading, unit=source_unit))
    spa.frame(1, _status(None, unit=new_unit))
    shown = spa.shown(60)
    assert shown.value == converted
    assert shown.last_value == converted

    spa.frame(61, _status(None, unit=source_unit))
    assert spa.shown(61).value == reading


# ── Wired into the client ─────────────────────────────────────────────────────


@pytest.fixture
def handshake_frames() -> list[bytes]:
    return (
        _frames_of("ew11_probe", (ControlConfiguration,), 1)
        + _frames_of("ew11_probe", (ControlConfiguration2,), 1)
        + _frames_of("ew11_idle", (StatusUpdate,), 1)
    )


def _without_reading(frame: bytes, *, circulation: bool = False) -> bytes:
    payload = bytearray(frame[5:-2])
    payload[2] = 0xFF
    if circulation:
        payload[13] |= 0x02
    else:
        payload[13] &= ~0x02
    return build_frame(frame[2], frame[3:5], bytes(payload))


async def test_the_client_expires_the_value_without_new_frames(
    handshake_frames: list[bytes], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The time limit runs out between frames, so the watchdog must notice."""
    monkeypatch.setattr(module, "STALE_GRACE", 0.0)
    monkeypatch.setattr(module, "MAX_READING_AGE", 0.3)
    monkeypatch.setattr(client_module, "MONITOR_INTERVAL", 0.02)
    monkeypatch.setattr(client_module, "STALE_AFTER", 60.0)
    client, transport = await _connected_client(handshake_frames)
    calls = 0

    def listener() -> None:
        nonlocal calls
        calls += 1

    client.subscribe(listener)
    try:
        status_frame = _frames_of("ew11_idle", (StatusUpdate,), 1)[0]
        transport.push(status_frame)  # a fresh reading, so the age starts now
        transport.push(_without_reading(status_frame))
        await asyncio.sleep(0.02)
        water = client.state.water_temperature
        assert water is not None
        assert water.status is CACHED
        assert water.value == 33.5
        assert client.state.status.current_temperature is None  # raw stays raw

        await asyncio.sleep(0.5)
        water = client.state.water_temperature
        assert water is not None
        assert water.status is EXPIRED
        assert water.value is None
        assert water.last_value == 33.5
        assert calls >= 2
        assert client.water_temperature_age is not None
    finally:
        await client.disconnect()


async def test_repeated_frames_without_reading_do_not_notify(
    handshake_frames: list[bytes], monkeypatch: pytest.MonkeyPatch
) -> None:
    """0xFF frames arrive three times a second; only a change of what is shown
    is worth waking every entity for."""
    monkeypatch.setattr(module, "STALE_GRACE", 0.0)
    client, transport = await _connected_client(handshake_frames)
    status_frame = _frames_of("ew11_idle", (StatusUpdate,), 1)[0]
    transport.push(_without_reading(status_frame))
    await asyncio.sleep(0.05)
    calls = 0

    def listener() -> None:
        nonlocal calls
        calls += 1

    client.subscribe(listener)
    try:
        for _ in range(5):
            transport.push(_without_reading(status_frame))
        await asyncio.sleep(0.05)
        assert calls == 0
    finally:
        await client.disconnect()
