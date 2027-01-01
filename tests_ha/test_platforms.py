"""Entities: which ones exist, what they show, what they send.

The spa is driven through a fake transport replaying real captured frames, so
the entities are built from the hardware description an actual controller sent.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import pytest
from ha_common import MockConfigEntry
from homeassistant.components.climate import (
    ATTR_HVAC_ACTION,
    ATTR_PRESET_MODE,
    HVACAction,
    HVACMode,
)
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_TEMPERATURE,
    CONF_HOST,
    CONF_PORT,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    Platform,
)
from homeassistant.core import (
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event

from custom_components.spacentral_for_balboa import async_setup_entry
from custom_components.spacentral_for_balboa.balboa import (
    water_temperature as water_module,
)
from custom_components.spacentral_for_balboa.balboa.framing import (
    FrameReader,
    build_frame,
)
from custom_components.spacentral_for_balboa.balboa.messages import (
    ControlConfiguration,
    ControlConfiguration2,
    FilterCycles,
    StatusUpdate,
    parse_frame,
)
from custom_components.spacentral_for_balboa.balboa.transport import Transport
from custom_components.spacentral_for_balboa.climate import BalboaClimate
from custom_components.spacentral_for_balboa.const import (
    CONF_CONNECTION,
    CONF_IDENTITY_SOURCE,
    CONNECTION_GATEWAY,
    DOMAIN,
    IDENTITY_ENTRY_ID,
    OPT_AUX_COUNT,
    OPT_HAS_BLOWER,
    OPT_HAS_CIRCULATION_PUMP,
    OPT_HAS_MISTER,
    OPT_LIGHT_COUNT,
    OPT_PUMP_COUNT,
)

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"


def _frames(name: str, kind: type, limit: int = 1) -> list[bytes]:
    raw = (FIXTURES / f"{name}.bin").read_bytes()
    out: list[bytes] = []
    for frame in FrameReader().feed(raw):
        if isinstance(parse_frame(frame), kind):
            out.append(frame)
            if len(out) >= limit:
                break
    return out


class ReplayTransport(Transport):
    """Serves captured frames, then waits."""

    def __init__(self, frames: list[bytes]) -> None:
        self.description = "replay"
        self._queue: asyncio.Queue[bytes] = asyncio.Queue()
        self._cycles: bytes | None = None
        for frame in frames:
            self._queue.put_nowait(frame)
            if frame[3:5].hex() == "bf23":
                self._cycles = frame
        self.written: list[bytes] = []
        self._connected = False

    @property
    def connected(self) -> bool:
        return self._connected

    async def connect(self) -> None:
        self._connected = True

    async def read(self) -> bytes:
        return await self._queue.get()

    async def write(self, data: bytes) -> None:
        self.written.append(data)
        if data[3:5].hex() == "bf23":
            # A real controller answers a filter-cycle write with the same
            # message type it was sent (balboa.messages.set_filter_cycles's
            # own docstring), so the write frame itself parses back as a
            # valid confirmation. Echo it immediately: without this, every
            # filter-cycle change would sit through the client's full
            # confirmation-retry timeout (client.FILTER_CYCLES_CONFIRM_TIMEOUT
            # x FILTER_CYCLES_ATTEMPTS) because this fake transport never
            # answers anything on its own.
            self._cycles = data
        if data[3:6].hex() == "bf2201" and self._cycles:
            self._queue.put_nowait(self._cycles)

    def feed(self, frame: bytes) -> None:
        self._queue.put_nowait(frame)

    async def close(self) -> None:
        self._connected = False


@pytest.fixture
async def spa(hass: HomeAssistant):
    """A fully set up spa, built from real captured configuration frames."""
    frames = (
        _frames("ew11_probe", ControlConfiguration)
        + _frames("ew11_probe", ControlConfiguration2)
        + _frames("ew11_probe", FilterCycles)
        + _frames("ew11_idle", StatusUpdate)
    )
    transport = ReplayTransport(frames)

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Whirlpool",
        data={
            CONF_CONNECTION: CONNECTION_GATEWAY,
            CONF_HOST: "192.168.0.56",
            CONF_PORT: 8899,
            CONF_IDENTITY_SOURCE: IDENTITY_ENTRY_ID,
        },
    )
    entry.add_to_hass(hass)

    with patch(
        "custom_components.spacentral_for_balboa.build_transport", return_value=transport
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    yield entry, transport

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_only_fitted_hardware_becomes_entities(hass: HomeAssistant, spa) -> None:
    """This spa has three pumps, one light, a blower -- and no mister or aux."""
    entry, _ = spa
    entities = er.async_get(hass).entities

    ids = {e.entity_id for e in entities.values() if e.config_entry_id == entry.entry_id}

    assert "climate.whirlpool" in ids
    assert "fan.whirlpool_pump_1" in ids
    assert "fan.whirlpool_pump_3" in ids
    assert "fan.whirlpool_blower" in ids
    assert "light.whirlpool_light_1" in ids

    # not fitted, so not invented
    assert "fan.whirlpool_pump_4" not in ids
    assert "light.whirlpool_light_2" not in ids
    assert not [i for i in ids if "mister" in i]
    assert not [i for i in ids if "aux" in i]


async def test_device_is_named_and_identified(hass: HomeAssistant, spa) -> None:
    entry, _ = spa
    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert device.identifiers == {(DOMAIN, entry.entry_id)}
    assert device.name == "Whirlpool"
    assert device.model == "BP6013G3"
    assert device.manufacturer == "Balboa Water Group"


async def test_climate_reports_the_captured_state(hass: HomeAssistant, spa) -> None:
    state = hass.states.get("climate.whirlpool")
    assert state is not None
    assert state.state == HVACMode.HEAT  # the capture has heat mode READY
    assert state.attributes["current_temperature"] == 33.5
    assert state.attributes[ATTR_TEMPERATURE] == 33.0
    assert state.attributes[ATTR_HVAC_ACTION] == HVACAction.IDLE
    assert state.attributes[ATTR_PRESET_MODE] == "high"
    assert state.attributes["target_temp_step"] == 0.5


async def test_setting_the_temperature_sends_a_command(hass: HomeAssistant, spa) -> None:
    _, transport = spa
    before = len(transport.written)

    await hass.services.async_call(
        Platform.CLIMATE,
        "set_temperature",
        {ATTR_ENTITY_ID: "climate.whirlpool", ATTR_TEMPERATURE: 34.0},
        blocking=True,
    )
    assert len(transport.written) > before
    # 0x44 = 68 = 34.0 °C in half degrees
    # The background fault log sweep also writes, so look for the command
    # rather than assuming it is the very last frame.
    assert any(f[3:6].hex() == "bf2044" for f in transport.written)


async def test_pump_is_off_and_can_be_switched_on(hass: HomeAssistant, spa) -> None:
    _, transport = spa
    assert hass.states.get("fan.whirlpool_pump_1").state == STATE_OFF

    before = len(transport.written)
    await hass.services.async_call(
        Platform.FAN,
        "turn_on",
        {ATTR_ENTITY_ID: "fan.whirlpool_pump_1"},
        blocking=True,
    )
    assert len(transport.written) > before
    assert any(f[3:6].hex() == "bf1104" for f in transport.written)  # toggle pump 1


async def test_single_speed_pump_has_one_speed(hass: HomeAssistant, spa) -> None:
    """Reported as 2 when running, but it is still a one-speed pump."""
    state = hass.states.get("fan.whirlpool_pump_1")
    assert state.attributes["percentage_step"] == 100


async def test_light_can_be_switched(
    hass: HomeAssistant, spa, monkeypatch: pytest.MonkeyPatch
) -> None:
    from custom_components.spacentral_for_balboa.balboa import client as client_module

    # Nothing answers the toggle here; keep the confirmation retries short.
    monkeypatch.setattr(client_module, "TOGGLE_CONFIRM_TIMEOUT", 0.05)
    _, transport = spa
    assert hass.states.get("light.whirlpool_light_1").state == STATE_OFF

    await hass.services.async_call(
        Platform.LIGHT,
        "turn_on",
        {ATTR_ENTITY_ID: "light.whirlpool_light_1"},
        blocking=True,
    )
    assert any(f[3:6].hex() == "bf1111" for f in transport.written)  # toggle light 1


async def test_light_shows_the_requested_state_until_confirmed(
    hass: HomeAssistant, spa, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It must not flip back to off while the status still lags the toggle,
    and must not keep claiming on once the switch was given up on."""
    from custom_components.spacentral_for_balboa.balboa import client as client_module

    monkeypatch.setattr(client_module, "TOGGLE_CONFIRM_TIMEOUT", 0.2)
    call = hass.async_create_task(
        hass.services.async_call(
            Platform.LIGHT,
            "turn_on",
            {ATTR_ENTITY_ID: "light.whirlpool_light_1"},
            blocking=True,
        )
    )
    await asyncio.sleep(0.05)
    assert hass.states.get("light.whirlpool_light_1").state == STATE_ON

    await call
    assert hass.states.get("light.whirlpool_light_1").state == STATE_OFF


async def test_binary_sensors_follow_the_capture(hass: HomeAssistant, spa) -> None:
    assert hass.states.get("binary_sensor.whirlpool_circulation_pump").state == STATE_ON
    assert hass.states.get("binary_sensor.whirlpool_heating").state == STATE_OFF


async def test_hold_switch_toggles_and_tracks_the_controller(
    hass: HomeAssistant, spa
) -> None:
    _, transport = spa
    switch_id = "switch.whirlpool_hold_mode"
    sensor_id = "binary_sensor.whirlpool_hold"
    normal = _frames("ew11_idle", StatusUpdate)[0]
    hold = build_frame(normal[2], normal[3:5], b"\x05" + normal[6:-2])
    command = b"\xbf\x11\x3c\x00"
    write = transport.write

    async def write_and_confirm(frame: bytes) -> None:
        await write(frame)
        if frame[3:7] == command:
            active = hass.states.get(sensor_id).state == STATE_ON  # confirmed state
            transport._queue.put_nowait(normal if active else hold)

    assert hass.states.get(switch_id).state == STATE_OFF
    with patch.object(transport, "write", side_effect=write_and_confirm):
        for action, expected in (
            ("toggle", STATE_ON),
            ("turn_on", STATE_ON),
            ("toggle", STATE_OFF),
            ("turn_off", STATE_OFF),
        ):
            await hass.services.async_call(
                Platform.SWITCH, action, {ATTR_ENTITY_ID: switch_id}, blocking=True
            )
            assert hass.states.get(switch_id).state == expected
            assert hass.states.get(sensor_id).state == expected

    # Panel and timer changes arrive as unsolicited controller state.
    for frame, expected in ((hold, STATE_ON), (normal, STATE_OFF)):
        transport._queue.put_nowait(frame)
        await hass.async_block_till_done()
        assert hass.states.get(switch_id).state == expected

    assert sum(frame[3:7] == command for frame in transport.written) == 2

    # Test mode: neither on nor off can be requested.
    transport._queue.put_nowait(
        build_frame(normal[2], normal[3:5], b"\x17" + normal[6:-2])
    )
    await hass.async_block_till_done()
    assert hass.states.get(switch_id).state == STATE_UNAVAILABLE
    assert hass.states.get(sensor_id).state == STATE_OFF


async def test_sensors_follow_the_capture(hass: HomeAssistant, spa) -> None:
    assert hass.states.get("sensor.whirlpool_water_temperature").state == "33.5"
    assert hass.states.get("sensor.whirlpool_heat_mode").state == "ready"
    assert hass.states.get("sensor.whirlpool_temperature_range").state == "high"
    # key `spa_time`, but the entity id follows its translated name "Spa clock"
    assert hass.states.get("sensor.whirlpool_spa_clock").state == "14:05"


def _without_reading(frame: bytes) -> bytes:
    """`frame` with no water temperature and the circulation pump stopped."""
    payload = bytearray(frame[5:-2])
    payload[2] = 0xFF
    payload[13] &= ~0x02
    return build_frame(frame[2], frame[3:5], bytes(payload))


async def _until(
    hass: HomeAssistant, entity_id: str, wanted: Callable[[State], bool]
) -> None:
    """Wait for the first state of `entity_id` that satisfies `wanted`."""
    reached = asyncio.Event()

    @callback
    def on_change(event: Event[EventStateChangedData]) -> None:
        new_state = event.data["new_state"]
        if new_state is not None and wanted(new_state):
            reached.set()

    unsubscribe = async_track_state_change_event(hass, entity_id, on_change)
    try:
        await asyncio.wait_for(reached.wait(), timeout=3)
    finally:
        unsubscribe()


async def test_water_temperature_survives_missing_readings_but_not_disconnect(
    hass: HomeAssistant, spa, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(water_module, "STALE_GRACE", 0.0)
    _, transport = spa
    sensor_id = "sensor.whirlpool_water_temperature"
    climate_id = "climate.whirlpool"
    original = _frames("ew11_idle", StatusUpdate)[0]
    missing = _without_reading(original)

    attributes = hass.states.get(sensor_id).attributes
    assert attributes["temperature_status"] == "measured"
    assert attributes["temperature_stale"] is False
    assert attributes["last_temperature"] is None
    assert attributes["last_measured_at"] is None

    transport.feed(missing)
    await hass.async_block_till_done()
    state = hass.states.get(sensor_id)
    assert state.state == "33.5"
    assert state.attributes["temperature_status"] == "cached"
    assert state.attributes["temperature_stale"] is True
    assert state.attributes["last_temperature"] == 33.5
    assert state.attributes["last_measured_at"] is not None
    assert hass.states.get(climate_id).attributes["current_temperature"] == 33.5
    assert hass.states.get("binary_sensor.whirlpool_circulation_pump").state == STATE_OFF

    transport.feed(original)  # A fresh reading can have the same value.
    await hass.async_block_till_done()
    assert hass.states.get(sensor_id).state == "33.5"
    assert hass.states.get(sensor_id).attributes["temperature_status"] == "measured"
    assert hass.states.get(sensor_id).attributes["temperature_stale"] is False

    transport.feed(missing)
    await hass.async_block_till_done()
    transport.feed(b"")  # EOF while displaying a cached value.
    await _until(hass, sensor_id, lambda state: state.state == STATE_UNAVAILABLE)
    assert hass.states.get(sensor_id).state == STATE_UNAVAILABLE
    assert hass.states.get(climate_id).state == STATE_UNAVAILABLE


async def test_water_temperature_expires_but_keeps_the_last_reading(
    hass: HomeAssistant, spa, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unknown, not unavailable: Home Assistant drops every attribute of an
    unavailable entity, and the attributes are what say how old the last
    reading is and what it was."""
    monkeypatch.setattr(water_module, "STALE_GRACE", 0.0)
    from custom_components.spacentral_for_balboa.balboa import client as client_module

    monkeypatch.setattr(water_module, "MAX_READING_AGE", 0.3)
    monkeypatch.setattr(client_module, "MONITOR_INTERVAL", 0.05)
    _, transport = spa
    sensor_id = "sensor.whirlpool_water_temperature"
    original = _frames("ew11_idle", StatusUpdate)[0]

    transport.feed(original)
    transport.feed(_without_reading(original))
    # No further frames: only the watchdog can notice the time limit.
    await _until(hass, sensor_id, lambda state: state.state == STATE_UNKNOWN)

    state = hass.states.get(sensor_id)
    assert state.attributes["temperature_status"] == "expired"
    assert state.attributes["temperature_stale"] is True
    assert state.attributes["last_temperature"] == 33.5
    assert state.attributes["last_measured_at"] is not None
    assert hass.states.get("climate.whirlpool").attributes["current_temperature"] is None


async def test_unload_leaves_nothing_behind(hass: HomeAssistant, spa) -> None:
    entry, _ = spa
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert (
        hass.states.get("climate.whirlpool") is None
        or hass.states.get("climate.whirlpool").state == "unavailable"
    )


async def test_filter_cycle_config_entities(hass: HomeAssistant, spa) -> None:
    """The captured configuration: cycle 1 from 08:00 for 5 h, cycle 2 enabled."""
    assert hass.states.get("time.whirlpool_filter_cycle_1_start").state == "08:00:00"
    assert hass.states.get("number.whirlpool_filter_cycle_1_duration").state == "300.0"
    assert hass.states.get("time.whirlpool_filter_cycle_2_start").state == "14:00:00"
    assert hass.states.get("switch.whirlpool_filter_cycle_2").state == STATE_ON


async def test_changing_a_filter_cycle_writes_the_whole_block(
    hass: HomeAssistant, spa
) -> None:
    """Start time and duration share one message, so both must survive a change."""
    _, transport = spa

    await hass.services.async_call(
        Platform.TIME,
        "set_value",
        {ATTR_ENTITY_ID: "time.whirlpool_filter_cycle_1_start", "time": "09:30:00"},
        blocking=True,
    )

    sent = next(f for f in reversed(transport.written) if f[3:5].hex() == "bf23")
    payload = sent[5:-2]
    assert payload[0] == 9 and payload[1] == 30  # new start
    assert payload[2] == 5 and payload[3] == 0  # duration untouched
    assert payload[4] == 0x8E  # cycle 2 still enabled, still 14:00


async def test_changing_a_duration_keeps_the_start(hass: HomeAssistant, spa) -> None:
    _, transport = spa

    await hass.services.async_call(
        Platform.NUMBER,
        "set_value",
        {
            ATTR_ENTITY_ID: "number.whirlpool_filter_cycle_2_duration",
            "value": 90,
        },
        blocking=True,
    )

    sent = next(f for f in reversed(transport.written) if f[3:5].hex() == "bf23")
    payload = sent[5:-2]
    assert payload[6] == 1 and payload[7] == 30  # 90 minutes
    assert payload[4] == 0x8E  # start hour and enable flag intact


async def test_setting_the_filter_cycle_2_start_time_updates_the_entity(
    hass: HomeAssistant, spa
) -> None:
    """Reported symptom: moving filter cycle 2's start time to 20:00 worked,

    but moving it back to 14:00 afterwards appeared to do nothing. Root
    cause was a lost confirmation leaving the cached value (and so the
    entity's displayed state) stuck at the pre-write time forever, which
    made a later change back to that same displayed value look like no
    change at all. This drives the entity both ways and checks the
    displayed state actually follows each write, not just the frame sent.
    """
    _, transport = spa
    assert hass.states.get("time.whirlpool_filter_cycle_2_start").state == "14:00:00"

    await hass.services.async_call(
        Platform.TIME,
        "set_value",
        {ATTR_ENTITY_ID: "time.whirlpool_filter_cycle_2_start", "time": "20:00:00"},
        blocking=True,
    )
    assert hass.states.get("time.whirlpool_filter_cycle_2_start").state == "20:00:00"
    sent = [f for f in transport.written if f[3:5].hex() == "bf23"]
    assert sent[-1][5:-2][4] == 0x94  # enable bit + hour 20

    await hass.services.async_call(
        Platform.TIME,
        "set_value",
        {ATTR_ENTITY_ID: "time.whirlpool_filter_cycle_2_start", "time": "14:00:00"},
        blocking=True,
    )
    assert hass.states.get("time.whirlpool_filter_cycle_2_start").state == "14:00:00"
    sent = [f for f in transport.written if f[3:5].hex() == "bf23"]
    assert sent[-1][5:-2][4] == 0x8E  # enable bit + hour 14


async def test_disabling_the_second_cycle_keeps_its_times(
    hass: HomeAssistant, spa
) -> None:
    _, transport = spa

    await hass.services.async_call(
        Platform.SWITCH,
        "turn_off",
        {ATTR_ENTITY_ID: "switch.whirlpool_filter_cycle_2"},
        blocking=True,
    )

    sent = next(f for f in reversed(transport.written) if f[3:5].hex() == "bf23")
    payload = sent[5:-2]
    assert payload[4] == 0x0E, "enable bit cleared, start hour 14 kept"


async def test_reminder_event_entity_exists(hass: HomeAssistant, spa) -> None:
    state = hass.states.get("event.whirlpool_reminder")
    assert state is not None
    assert "filter" in state.attributes["event_types"]


def _with_reminder(frame: bytes, code: int) -> bytes:
    """The same status frame, with the reminder `code` standing."""
    payload = bytearray(frame[5:-2])
    payload[1] = 0x03 if code else 0x00
    payload[6] = code
    return build_frame(frame[2], frame[3:5], bytes(payload))


async def _press_clear_reminder(hass: HomeAssistant) -> None:
    await hass.services.async_call(
        Platform.BUTTON,
        "press",
        {ATTR_ENTITY_ID: "button.whirlpool_clear_reminder"},
        blocking=True,
    )


async def test_clear_reminder_button(hass: HomeAssistant, spa) -> None:
    """Without a reminder it does nothing; with one it sends a single toggle."""
    _, transport = spa
    idle = _frames("ew11_idle", StatusUpdate)[0]
    clear = "bf1103"

    await _press_clear_reminder(hass)
    assert not any(f[3:6].hex() == clear for f in transport.written)

    transport._queue.put_nowait(_with_reminder(idle, 0x04))
    await asyncio.sleep(0.05)
    assert hass.states.get("sensor.whirlpool_reminder").state == "filter"

    press = hass.async_create_task(_press_clear_reminder(hass))
    await asyncio.sleep(0.05)
    assert not any(f[3:6].hex() == clear for f in transport.written)
    # Sent only once a new status confirms the reminder is still standing.
    transport._queue.put_nowait(_with_reminder(idle, 0x04))
    await asyncio.sleep(0.05)
    # The spa moves on to the next reminder, which must be left standing.
    transport._queue.put_nowait(_with_reminder(idle, 0x0A))
    await press
    assert sum(f[3:6].hex() == clear for f in transport.written) == 1
    assert hass.states.get("sensor.whirlpool_reminder").state == "ph"


async def test_unconfirmed_clear_fails(
    hass: HomeAssistant, spa, monkeypatch: pytest.MonkeyPatch
) -> None:
    from custom_components.spacentral_for_balboa.balboa import client as client_module

    monkeypatch.setattr(client_module, "TOGGLE_CONFIRM_TIMEOUT", 0.05)
    _, transport = spa
    idle = _frames("ew11_idle", StatusUpdate)[0]
    transport._queue.put_nowait(_with_reminder(idle, 0x04))
    await asyncio.sleep(0.05)
    with pytest.raises(HomeAssistantError) as raised:
        await _press_clear_reminder(hass)
    assert raised.value.translation_key == "reminder_not_cleared"


async def test_unknown_message_is_shown_but_not_cleared(hass: HomeAssistant, spa) -> None:
    entry, transport = spa
    idle = _frames("ew11_idle", StatusUpdate)[0]
    transport._queue.put_nowait(_with_reminder(idle, 0x1E))
    await asyncio.sleep(0.05)

    assert hass.states.get("sensor.whirlpool_reminder").state == "other"
    event = hass.states.get("event.whirlpool_reminder")
    assert event.attributes["event_type"] == "other"
    fired_at = event.state

    # Another unlisted code is another message.
    transport._queue.put_nowait(_with_reminder(idle, 0x1F))
    await asyncio.sleep(0.05)
    assert hass.states.get("event.whirlpool_reminder").state != fired_at

    from custom_components.spacentral_for_balboa.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["spa"]["status"]["notification_code"] == 0x1F

    with pytest.raises(HomeAssistantError) as raised:
        await _press_clear_reminder(hass)
    assert raised.value.translation_key == "unknown_reminder"
    assert not any(f[3:6].hex() == "bf1103" for f in transport.written)


async def test_diagnostics_hide_the_address(hass: HomeAssistant, spa) -> None:
    from homeassistant.components.diagnostics import REDACTED

    from custom_components.spacentral_for_balboa.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    entry, _ = spa
    data = await async_get_config_entry_diagnostics(hass, entry)

    assert data["entry"]["data"]["host"] == REDACTED
    assert data["spa"]["model"] == "BP6013G3"
    assert data["spa"]["has_mac"] is False
    assert data["entry"]["identity_key_is_entry_id"] is True
    assert data["connection"]["crc_errors"] == 0
    assert data["spa"]["water_temperature"]["status"] == "measured"
    assert data["spa"]["water_temperature"]["value"] == 33.5
    assert data["spa"]["water_temperature"]["seconds_since_reading"] is not None


async def test_filter_cycle_entities_exist_without_the_frame(
    hass: HomeAssistant,
) -> None:
    """A lost filter cycle frame must not make the entities disappear forever.

    Platform setup runs once, so anything conditional on a frame that can be
    lost to a bus collision would never come back.
    """
    frames = (
        _frames("ew11_probe", ControlConfiguration)
        + _frames("ew11_probe", ControlConfiguration2)
        + _frames("ew11_idle", StatusUpdate)
    )  # deliberately no FilterCycles
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Pool",
        data={
            CONF_CONNECTION: CONNECTION_GATEWAY,
            CONF_HOST: "192.168.0.23",
            CONF_PORT: 8899,
            CONF_IDENTITY_SOURCE: IDENTITY_ENTRY_ID,
        },
    )
    entry.add_to_hass(hass)

    with patch(
        "custom_components.spacentral_for_balboa.build_transport",
        return_value=ReplayTransport(frames),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    try:
        state = hass.states.get("time.pool_filter_cycle_1_start")
        assert state is not None, "entity must exist even without the frame"
        assert state.state == "unknown"
    finally:
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_circulation_pump_exists_without_the_hardware_frame(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Some controllers (observed: SIBP2P/Colossus) never answer the hardware
    descriptor request at all -- the circulation pump's *value* comes from the
    status broadcast regardless, so it must not be gated on that frame ever
    arriving."""
    from custom_components.spacentral_for_balboa.balboa import client as client_module

    monkeypatch.setattr(client_module, "CONFIGURATION_TIMEOUT", 0.1)

    frames = _frames("ew11_probe", ControlConfiguration) + _frames(
        "ew11_idle", StatusUpdate
    )  # deliberately no ControlConfiguration2
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Pool",
        data={
            CONF_CONNECTION: CONNECTION_GATEWAY,
            CONF_HOST: "192.168.0.23",
            CONF_PORT: 8899,
            CONF_IDENTITY_SOURCE: IDENTITY_ENTRY_ID,
        },
    )
    entry.add_to_hass(hass)

    with patch(
        "custom_components.spacentral_for_balboa.build_transport",
        return_value=ReplayTransport(frames),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    try:
        state = hass.states.get("binary_sensor.pool_circulation_pump")
        assert state is not None, "entity must exist even without the hardware frame"
        assert state.state == STATE_ON
    finally:
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


#: Hardware descriptor of a BP6013G1 on setup S01, captured by the reporter of
#: issue #2: two pumps, one light, flags byte 0x50 -- no circulation pump.
BP6013G1_S01_HARDWARE = bytes.fromhex("7e0b0abf2e060001500000547e")


async def test_circulation_pump_sensor_is_not_created_for_a_spa_without_one(
    hass: HomeAssistant,
) -> None:
    """A controller reporting no circulation pump gets no sensor for it, and
    the leftover from an older version is removed from the registry."""
    frames = [
        *_frames("ew11_probe", ControlConfiguration),
        BP6013G1_S01_HARDWARE,
        *_frames("ew11_probe", FilterCycles),
        *_frames("ew11_idle", StatusUpdate),
    ]
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Pool",
        data={
            CONF_CONNECTION: CONNECTION_GATEWAY,
            CONF_HOST: "192.168.0.23",
            CONF_PORT: 8899,
            CONF_IDENTITY_SOURCE: IDENTITY_ENTRY_ID,
        },
    )
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    unique_id = f"{entry.entry_id}_circulation_pump"
    registry.async_get_or_create(
        Platform.BINARY_SENSOR, DOMAIN, unique_id, config_entry=entry
    )

    with patch(
        "custom_components.spacentral_for_balboa.build_transport",
        return_value=ReplayTransport(frames),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    try:
        assert (
            registry.async_get_entity_id(Platform.BINARY_SENSOR, DOMAIN, unique_id)
            is None
        )
        assert hass.states.get("binary_sensor.pool_circulation_pump") is None
        # the rest of the hardware is still there
        assert hass.states.get("fan.pool_pump_1") is not None
        assert hass.states.get("fan.pool_pump_2") is not None
        assert hass.states.get("binary_sensor.pool_heating") is not None
    finally:
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_manual_hardware_without_circulation_pump_creates_no_sensor(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The manual fallback's "no circulation pump" answer is respected."""
    from custom_components.spacentral_for_balboa.balboa import client as client_module

    monkeypatch.setattr(client_module, "CONFIGURATION_TIMEOUT", 0.1)

    frames = _frames("ew11_probe", ControlConfiguration) + _frames(
        "ew11_idle", StatusUpdate
    )  # deliberately no ControlConfiguration2
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Pool",
        data={
            CONF_CONNECTION: CONNECTION_GATEWAY,
            CONF_HOST: "192.168.0.23",
            CONF_PORT: 8899,
            CONF_IDENTITY_SOURCE: IDENTITY_ENTRY_ID,
        },
        options={OPT_PUMP_COUNT: 1, OPT_HAS_CIRCULATION_PUMP: False},
    )
    entry.add_to_hass(hass)

    with patch(
        "custom_components.spacentral_for_balboa.build_transport",
        return_value=ReplayTransport(frames),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    try:
        assert hass.states.get("binary_sensor.pool_circulation_pump") is None
        assert hass.states.get("fan.pool_pump_1") is not None
    finally:
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_manual_hardware_options_create_entities_without_the_frame(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The SIBP2P fallback: counts entered through the config/options flow
    stand in for a hardware descriptor the controller will never send."""
    from custom_components.spacentral_for_balboa.balboa import client as client_module

    monkeypatch.setattr(client_module, "CONFIGURATION_TIMEOUT", 0.1)

    frames = _frames("ew11_probe", ControlConfiguration) + _frames(
        "ew11_idle", StatusUpdate
    )  # deliberately no ControlConfiguration2
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Pool",
        data={
            CONF_CONNECTION: CONNECTION_GATEWAY,
            CONF_HOST: "192.168.0.23",
            CONF_PORT: 8899,
            CONF_IDENTITY_SOURCE: IDENTITY_ENTRY_ID,
        },
        options={
            OPT_PUMP_COUNT: 2,
            OPT_LIGHT_COUNT: 1,
            OPT_HAS_BLOWER: True,
            OPT_HAS_CIRCULATION_PUMP: True,
        },
    )
    entry.add_to_hass(hass)

    with patch(
        "custom_components.spacentral_for_balboa.build_transport",
        return_value=ReplayTransport(frames),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    try:
        entities = er.async_get(hass).entities
        ids = {
            e.entity_id for e in entities.values() if e.config_entry_id == entry.entry_id
        }
        assert "fan.pool_pump_1" in ids
        assert "fan.pool_pump_2" in ids
        assert "fan.pool_blower" in ids
        assert "light.pool_light_1" in ids
        assert hass.states.get("binary_sensor.pool_circulation_pump") is not None

        # entered as 2 pumps, 1 light -- nothing beyond that is invented
        assert "fan.pool_pump_3" not in ids
        assert "light.pool_light_2" not in ids
    finally:
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_manual_hardware_options_are_ignored_once_hardware_answers(
    hass: HomeAssistant,
) -> None:
    """Real hardware always wins: a leftover manual guess must not add or
    remove anything once the controller reports for itself."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Whirlpool",
        data={
            CONF_CONNECTION: CONNECTION_GATEWAY,
            CONF_HOST: "192.168.0.56",
            CONF_PORT: 8899,
            CONF_IDENTITY_SOURCE: IDENTITY_ENTRY_ID,
        },
        options={OPT_PUMP_COUNT: 6, OPT_LIGHT_COUNT: 2},
    )
    entry.add_to_hass(hass)
    frames = (
        _frames("ew11_probe", ControlConfiguration)
        + _frames("ew11_probe", ControlConfiguration2)
        + _frames("ew11_probe", FilterCycles)
        + _frames("ew11_idle", StatusUpdate)
    )

    with patch(
        "custom_components.spacentral_for_balboa.build_transport",
        return_value=ReplayTransport(frames),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    try:
        entities = er.async_get(hass).entities
        ids = {
            e.entity_id for e in entities.values() if e.config_entry_id == entry.entry_id
        }
        # the real capture has three pumps and one light, not the six/two
        # left over in options
        assert "fan.whirlpool_pump_3" in ids
        assert "fan.whirlpool_pump_4" not in ids
        assert "light.whirlpool_light_2" not in ids
    finally:
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_options_flow_hides_hardware_fields_once_hardware_is_known(
    hass: HomeAssistant, spa
) -> None:
    """No point offering counts that `apply_manual_hardware` would never read."""
    entry, _ = spa
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert OPT_PUMP_COUNT not in result["data_schema"].schema


async def test_options_flow_offers_hardware_fields_while_hardware_is_missing(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    from custom_components.spacentral_for_balboa.balboa import client as client_module

    monkeypatch.setattr(client_module, "CONFIGURATION_TIMEOUT", 0.1)

    frames = _frames("ew11_probe", ControlConfiguration) + _frames(
        "ew11_idle", StatusUpdate
    )  # deliberately no ControlConfiguration2
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Pool",
        data={
            CONF_CONNECTION: CONNECTION_GATEWAY,
            CONF_HOST: "192.168.0.23",
            CONF_PORT: 8899,
            CONF_IDENTITY_SOURCE: IDENTITY_ENTRY_ID,
        },
    )
    entry.add_to_hass(hass)

    # Kept patched for the whole test: saving the options reloads the entry,
    # which builds a transport again -- a fresh replay each time, since the
    # first one has already served its frames.
    with patch(
        "custom_components.spacentral_for_balboa.build_transport",
        side_effect=lambda _data: ReplayTransport(frames),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        try:
            result = await hass.config_entries.options.async_init(entry.entry_id)
            assert OPT_PUMP_COUNT in result["data_schema"].schema

            result = await hass.config_entries.options.async_configure(
                result["flow_id"],
                {
                    OPT_PUMP_COUNT: 1,
                    OPT_LIGHT_COUNT: 0,
                    OPT_AUX_COUNT: 0,
                    OPT_HAS_BLOWER: False,
                    OPT_HAS_CIRCULATION_PUMP: False,
                    OPT_HAS_MISTER: False,
                },
            )
            assert result["type"] is FlowResultType.CREATE_ENTRY
            await hass.async_block_till_done()

            # the reload the options change triggers must pick the new count up
            entities = er.async_get(hass).entities
            ids = {
                e.entity_id
                for e in entities.values()
                if e.config_entry_id == entry.entry_id
            }
            assert "fan.pool_pump_1" in ids
        finally:
            await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()


async def test_last_fault_sensor_exists_without_data(hass: HomeAssistant, spa) -> None:
    """Created regardless: the fault log answers only on request."""
    state = hass.states.get("sensor.whirlpool_last_fault")
    assert state is not None
    assert state.state == "unknown"


async def test_last_fault_is_requested_during_setup(hass: HomeAssistant, spa) -> None:
    _, transport = spa
    assert any(f.hex() == "7e080abf222000001c7e" for f in transport.written)


def test_climate_provides_the_native_names() -> None:
    """Home Assistant drops the old names in 2027.11."""
    assert {
        "native_temperature_unit",
        "native_current_temperature",
        "native_target_temperature",
    } <= vars(BalboaClimate).keys()


async def test_a_cancelled_setup_leaves_nothing_running(hass: HomeAssistant) -> None:
    transport = ReplayTransport([])
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_CONNECTION: CONNECTION_GATEWAY})
    before = asyncio.all_tasks()
    with patch(
        "custom_components.spacentral_for_balboa.build_transport",
        return_value=transport,
    ):
        setup = asyncio.create_task(async_setup_entry(hass, entry))
        await asyncio.sleep(0.05)
        assert transport.connected
        setup.cancel()
        await asyncio.gather(setup, return_exceptions=True)
    assert not transport.connected
    assert not {t for t in asyncio.all_tasks() - before if not t.done()}


async def test_an_unconfirmed_filter_change_is_reported(hass: HomeAssistant, spa) -> None:
    """The controller ignores the write: the user must hear about it."""
    _, transport = spa
    answer = transport.write

    async def ignore_filter_writes(data: bytes) -> None:
        if data[3:5].hex() != "bf23":
            await answer(data)

    with (
        patch.object(transport, "write", ignore_filter_writes),
        pytest.raises(HomeAssistantError),
    ):
        await hass.services.async_call(
            "time",
            "set_value",
            {ATTR_ENTITY_ID: "time.whirlpool_filter_cycle_1_start", "time": "09:30:00"},
            blocking=True,
        )
    assert hass.states.get("time.whirlpool_filter_cycle_1_start").state == "08:00:00"
