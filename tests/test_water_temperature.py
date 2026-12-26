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
    priming: bool = False,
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
        priming=priming,
    )


class Spa:
    """A tracker plus the frame it last saw, driven by explicit seconds."""

    def __init__(self, *, has_circulation_pump: bool | None = True) -> None:
        self.tracker = WaterTemperatureTracker()
        self.has_circulation_pump = has_circulation_pump
        self.status: StatusUpdate | None = None

    def frame(self, at: float, status: StatusUpdate) -> Spa:
        self.status = status
        self.tracker.observe(
            status,
            at,
            START + timedelta(seconds=at),
            has_circulation_pump=self.has_circulation_pump,
        )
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
    spa = Spa().frames(0, FLOW_SETTLE, _status(None, circulation=True))
    assert spa.tracker.evaluate(spa.status, FLOW_SETTLE) is None


def test_a_sensor_dead_from_the_start_is_a_sensor_fault() -> None:
    end = FLOW_SETTLE + 1
    shown = Spa().frames(0, end, _status(None, circulation=True)).shown(end)
    assert shown == WaterTemperature(None, SENSOR_FAULT)
    assert shown.stale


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


def test_a_ready_mode_poll_never_shows_a_fault() -> None:
    """Flow with readings, half an hour of rest, then the pump starts and the
    reading follows only after a while: every second of it is fine."""
    spa = Spa().frames(0, 300, _status(33.5, circulation=True))
    resting = _status(None)
    starting = _status(None, circulation=True)
    for at in range(301, 2100):
        spa.frame(at, resting)
        assert spa.shown(at).value == 33.5
    for at in range(2100, 2100 + int(FLOW_SETTLE) + 1):
        spa.frame(at, starting)
        assert spa.shown(at).status is CACHED

    spa.frame(2100 + FLOW_SETTLE + 1, _status(33.0, circulation=True))
    assert spa.shown(2100 + FLOW_SETTLE + 1).status is MEASURED


def test_a_held_reading_at_pump_start_does_not_cut_the_settling_short() -> None:
    spa = Spa().frame(0, _status(33.5)).frame(10, _status(33.5, circulation=True))
    spa.frames(11, 10 + FLOW_SETTLE, _status(None, circulation=True))
    assert spa.shown(10 + FLOW_SETTLE).status is CACHED


def test_priming_is_not_flow() -> None:
    """After a power cycle the pump runs for minutes without a reading."""
    spa = Spa().frame(0, _status(33.5))
    spa.frames(60, 400, _status(None, circulation=True, priming=True))
    assert spa.shown(400).status is CACHED
    # The settling time starts only when priming ends.
    spa.frames(401, 401 + FLOW_SETTLE, _status(None, circulation=True))
    assert spa.shown(401 + FLOW_SETTLE).status is CACHED


def test_flow_without_any_reading_is_a_sensor_fault() -> None:
    end = 10 + FLOW_SETTLE + 1
    spa = Spa().frame(0, _status(33.5)).frames(10, end, _status(None, circulation=True))
    shown = spa.shown(end)
    assert shown.value is None
    assert shown.status is SENSOR_FAULT
    assert shown.last_value == 33.5


def _reading_until(last: float) -> Spa:
    """Settled flow with readings up to `last`."""
    return Spa().frames(last - FLOW_SETTLE - 10, last, _status(33.5, circulation=True))


def test_readings_stopping_during_flow_are_a_sensor_fault() -> None:
    spa = _reading_until(0)
    spa.frames(1, SENSOR_FAULT_AFTER, _status(None, circulation=True))
    assert spa.shown(SENSOR_FAULT_AFTER).status is CACHED
    spa.frame(SENSOR_FAULT_AFTER + 1, _status(None, circulation=True))
    assert spa.shown(SENSOR_FAULT_AFTER + 1).status is SENSOR_FAULT


def test_a_sensor_fault_lasts_until_the_next_reading() -> None:
    """The value from before the failure is not shown again once flow stops."""
    spa = _reading_until(0)
    spa.frames(1, SENSOR_FAULT_AFTER + 1, _status(None, circulation=True))
    assert spa.shown(SENSOR_FAULT_AFTER + 1).status is SENSOR_FAULT

    spa.frame(SENSOR_FAULT_AFTER + 2, _status(None))
    assert spa.shown(SENSOR_FAULT_AFTER + 2).status is SENSOR_FAULT

    spa.frame(60, _status(33.0, circulation=True))
    assert spa.shown(60).status is MEASURED


@pytest.mark.parametrize(
    ("has_circulation_pump", "expected"),
    # None: no hardware descriptor, so pump 1 may well bypass the heater.
    [(False, SENSOR_FAULT), (True, CACHED), (None, CACHED)],
)
def test_pump_1_only_counts_as_flow_without_a_circulation_pump(
    has_circulation_pump: bool | None, expected: WaterTemperatureStatus
) -> None:
    end = 10 + FLOW_SETTLE + 1
    spa = Spa(has_circulation_pump=has_circulation_pump).frame(0, _status(33.5))
    spa.frames(10, end, _status(None, pumps=(2, 0, 0, 0, 0, 0)))
    assert spa.shown(end).status is expected


def test_a_circulation_pump_seen_running_overrides_the_descriptor() -> None:
    end = 10 + FLOW_SETTLE + 1
    spa = Spa(has_circulation_pump=False).frame(0, _status(33.5, circulation=True))
    spa.frames(10, end, _status(None, pumps=(2, 0, 0, 0, 0, 0)))
    assert spa.shown(end).status is CACHED


def test_jet_pumps_do_not_count_as_flow() -> None:
    """They usually bypass the heater loop, where the sensors sit."""
    end = 10 + FLOW_SETTLE + 1
    spa = Spa(has_circulation_pump=False).frame(0, _status(33.5))
    spa.frames(10, end, _status(None, pumps=(0, 2, 2, 0, 0, 0)))
    assert spa.shown(end).status is CACHED


def test_a_gap_without_frames_is_not_flow() -> None:
    """The controller may have restarted, whether or not the link dropped."""
    spa = _reading_until(0)
    assert spa.shown(18).status is CACHED  # the watchdog evaluates meanwhile
    assert spa.shown(60).status is CACHED

    spa.frames(60, 60 + FLOW_SETTLE, _status(None, circulation=True))
    assert spa.shown(60 + FLOW_SETTLE).status is CACHED


def test_the_age_keeps_counting_across_an_outage() -> None:
    spa = Spa().frame(0, _status(33.5))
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
        before = calls
        assert water.value == 33.5
        assert client.state.status.current_temperature is None  # raw stays raw

        await asyncio.sleep(0.5)
        water = client.state.water_temperature
        assert water is not None
        assert water.status is EXPIRED
        assert water.value is None
        assert water.last_value == 33.5
        assert calls == before + 1, "the watchdog tells the entities, once"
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


async def test_a_changed_reading_notifies_once(
    handshake_frames: list[bytes],
) -> None:
    client, transport = await _connected_client(handshake_frames)
    status_frame = _frames_of("ew11_idle", (StatusUpdate,), 1)[0]

    def with_temperature(raw: int) -> bytes:
        payload = bytearray(status_frame[5:-2])
        payload[2] = raw
        return build_frame(status_frame[2], status_frame[3:5], bytes(payload))

    calls = 0

    def listener() -> None:
        nonlocal calls
        calls += 1

    client.subscribe(listener)
    try:
        transport.push(with_temperature(68))
        await asyncio.sleep(0.02)
        assert client.state.water_temperature == WaterTemperature(34.0, MEASURED)
        assert calls == 1

        # A single dropped reading is nobody's business.
        transport.push(with_temperature(0xFF))
        await asyncio.sleep(0.02)
        transport.push(with_temperature(68))
        await asyncio.sleep(0.02)
        assert calls == 1
    finally:
        await client.disconnect()


@pytest.mark.parametrize("reported", [True, False])
async def test_the_client_passes_on_whether_a_circulation_pump_is_fitted(
    handshake_frames: list[bytes], monkeypatch: pytest.MonkeyPatch, reported: bool
) -> None:
    seen: list[bool | None] = []
    observe = WaterTemperatureTracker.observe

    def spy(self, *args, has_circulation_pump=None) -> None:  # type: ignore[no-untyped-def]
        seen.append(has_circulation_pump)
        observe(self, *args, has_circulation_pump=has_circulation_pump)

    monkeypatch.setattr(WaterTemperatureTracker, "observe", spy)
    monkeypatch.setattr(client_module, "CONFIGURATION_TIMEOUT", 0.05)
    frames = handshake_frames if reported else handshake_frames[-1:]
    client, _ = await _connected_client(frames)
    await client.disconnect()
    assert seen[-1] is (True if reported else None)
