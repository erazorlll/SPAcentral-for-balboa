"""Command paths of the client, including the multi-speed toggle logic.

The local spa has only single-speed pumps, so the multi-speed behaviour is
driven with a synthetic hardware configuration -- it must work for other people's
installations even though it cannot be exercised on this hardware.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from dataclasses import replace

import pytest
from balboa.client import (
    TOGGLE_LIMIT,
    TOGGLE_LOST_AFTER_STATUSES,
    HoldCommandError,
    SpaClient,
)
from balboa.const import HeatMode, TemperatureRange, TemperatureUnit, ToggleItem
from balboa.framing import build_frame
from balboa.messages import (
    ControlConfiguration2,
    SetTemperatureMessage,
    SetTimeMessage,
    StatusUpdate,
    parse_frame,
)
from balboa.state import SpaState
from balboa.transport import FrameNotSentError

from .test_client import FakeTransport

STATUS_IDLE = bytes.fromhex(
    "7e20ffaf130000430e0b000003060b0c000002000000000000420000001e0000467e"
)


def _client_with(state: SpaState) -> tuple[SpaClient, FakeTransport]:
    transport = FakeTransport([])
    client = SpaClient(transport)
    client._state = state
    transport._connected = True
    return client, transport


@pytest.fixture
def single_speed_state() -> SpaState:
    return SpaState(
        status=parse_frame(STATUS_IDLE),
        hardware=ControlConfiguration2(
            channel=0x0A,
            raw=b"",
            pumps=(1, 0, 0, 0, 0, 0),
            lights=(True, False),
            aux=(True, False),
            blower_speeds=1,
            circulation_pump=True,
            mister=True,
        ),
    )


@pytest.fixture
def two_speed_state() -> SpaState:
    """Hardware this spa does not have, but other installations do."""
    return SpaState(
        status=parse_frame(STATUS_IDLE),
        hardware=ControlConfiguration2(
            channel=0x0A,
            raw=b"",
            pumps=(2, 0, 0, 0, 0, 0),
            lights=(False, False),
            aux=(False, False),
            blower_speeds=2,
            circulation_pump=False,
            mister=False,
        ),
    )


async def test_set_target_temperature_uses_the_spa_unit(
    single_speed_state: SpaState,
) -> None:
    client, transport = _client_with(single_speed_state)
    await client.set_target_temperature(34.0)
    message = parse_frame(transport.written[-1])
    assert isinstance(message, SetTemperatureMessage)
    assert message.raw_value == 68  # celsius, half degrees


async def test_set_target_temperature_retries_until_confirmed(
    single_speed_state: SpaState,
) -> None:
    """A write can be lost to a bus collision like any other frame; unlike a
    toggle there is nothing else that would notice and correct a dropped one,
    so this must retry like `set_pump`/`set_heat_mode` do."""
    client, _transport = _client_with(single_speed_state)

    original_send = client._send
    sent = 0

    async def drop_first_then_confirm(frame: bytes) -> None:
        nonlocal sent
        sent += 1
        await original_send(frame)
        if sent < 2:
            return  # first write "lost to a collision": state does not move
        message = parse_frame(frame)
        assert isinstance(message, SetTemperatureMessage)
        status = client.state.status
        assert status is not None
        client._state = client._state.with_status(
            replace(status, target_temperature=message.raw_value / 2)
        )

    client._send = drop_first_then_confirm  # type: ignore[method-assign]
    await client.set_target_temperature(34.0)

    assert sent == 2
    assert client.pending_target_temperature is None


async def test_set_target_temperature_stops_once_confirmed(
    single_speed_state: SpaState,
) -> None:
    client, transport = _client_with(single_speed_state)

    original_send = client._send

    async def send_and_confirm(frame: bytes) -> None:
        await original_send(frame)
        message = parse_frame(frame)
        assert isinstance(message, SetTemperatureMessage)
        status = client.state.status
        assert status is not None
        client._state = client._state.with_status(
            replace(status, target_temperature=message.raw_value / 2)
        )

    client._send = send_and_confirm  # type: ignore[method-assign]
    await client.set_target_temperature(34.0)

    assert len(transport.written) == 1
    assert client.pending_target_temperature is None


async def test_set_target_temperature_reports_pending_value_while_in_flight(
    single_speed_state: SpaState,
) -> None:
    """The entity should see the requested value immediately, not the stale
    confirmed one, while a write is still working its way to the controller."""
    client, _transport = _client_with(single_speed_state)

    task = asyncio.create_task(client.set_target_temperature(34.0))
    await asyncio.sleep(0)  # let it send and start waiting for confirmation
    assert client.pending_target_temperature == 34.0

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_set_target_temperature_superseded_by_newer_call(
    single_speed_state: SpaState,
) -> None:
    """A burst of "+" presses must not have every call keep retrying and
    fighting the newer ones for the bus -- only the final target matters."""
    client, transport = _client_with(single_speed_state)

    original_send = client._send

    async def send_and_confirm(frame: bytes) -> None:
        await original_send(frame)
        message = parse_frame(frame)
        assert isinstance(message, SetTemperatureMessage)
        status = client.state.status
        assert status is not None
        client._state = client._state.with_status(
            replace(status, target_temperature=message.raw_value / 2)
        )

    client._send = send_and_confirm  # type: ignore[method-assign]

    first = asyncio.create_task(client.set_target_temperature(31.0))
    await asyncio.sleep(0)  # let the first call send its opening frame
    await client.set_target_temperature(35.0)
    await first

    assert client.pending_target_temperature is None
    last_message = parse_frame(transport.written[-1])
    assert isinstance(last_message, SetTemperatureMessage)
    assert last_message.raw_value == 70  # 35.0 celsius, half degrees
    # the superseded call must stop retrying rather than fight for the bus
    assert len(transport.written) < 2 * TOGGLE_LIMIT


def _confirm_clock(client: SpaClient) -> None:
    """Fold a `SetTimeMessage` write back into the status, as the spa would."""
    original_send = client._send

    async def send_and_confirm(frame: bytes) -> None:
        await original_send(frame)
        message = parse_frame(frame)
        assert isinstance(message, SetTimeMessage)
        status = client.state.status
        assert status is not None
        client._state = client._state.with_status(
            replace(status, hour=message.hour, minute=message.minute)
        )

    client._send = send_and_confirm  # type: ignore[method-assign]


async def test_set_clock(single_speed_state: SpaState) -> None:
    client, transport = _client_with(single_speed_state)
    _confirm_clock(client)
    await client.set_clock(7, 45)
    assert len(transport.written) == 1
    message = parse_frame(transport.written[-1])
    assert isinstance(message, SetTimeMessage)
    assert (message.hour, message.minute) == (7, 45)
    assert message.twenty_four_hour is True


async def test_set_clock_retries_until_confirmed(single_speed_state: SpaState) -> None:
    """`set_time` has no acknowledgement and nothing else corrects a dropped
    one, so a lost frame must be retried rather than left for an hour."""
    client, transport = _client_with(single_speed_state)

    original_send = client._send
    sent = 0

    async def drop_first_then_confirm(frame: bytes) -> None:
        nonlocal sent
        sent += 1
        await original_send(frame)
        if sent < 2:
            return  # first write "lost to a collision": the clock does not move
        message = parse_frame(frame)
        assert isinstance(message, SetTimeMessage)
        status = client.state.status
        assert status is not None
        client._state = client._state.with_status(
            replace(status, hour=message.hour, minute=message.minute)
        )

    client._send = drop_first_then_confirm  # type: ignore[method-assign]
    await client.set_clock(7, 45)

    assert sent == 2
    assert len(transport.written) == 2


async def test_set_clock_confirms_when_the_minute_rolls_over(
    single_speed_state: SpaState,
) -> None:
    """The secondsless spa clock may tick past the requested minute during the
    write/confirm exchange; that must still count as confirmed."""
    client, transport = _client_with(single_speed_state)

    original_send = client._send

    async def confirm_one_minute_late(frame: bytes) -> None:
        await original_send(frame)
        message = parse_frame(frame)
        assert isinstance(message, SetTimeMessage)
        status = client.state.status
        assert status is not None
        client._state = client._state.with_status(
            replace(status, hour=message.hour, minute=message.minute + 1)
        )

    client._send = confirm_one_minute_late  # type: ignore[method-assign]
    await client.set_clock(7, 45)

    assert len(transport.written) == 1


async def test_set_temperature_unit(single_speed_state: SpaState) -> None:
    client, transport = _client_with(single_speed_state)
    await client.set_temperature_unit(TemperatureUnit.FAHRENHEIT)
    assert transport.written[-1][3:5] == b"\xbf\x27"


async def test_toggle_item_passthrough(single_speed_state: SpaState) -> None:
    client, transport = _client_with(single_speed_state)
    await client.toggle_item(ToggleItem.SOAK)
    assert parse_frame(transport.written[-1]).item is ToggleItem.SOAK


async def test_set_aux(single_speed_state: SpaState) -> None:
    client, transport = _client_with(single_speed_state)
    _controller_follows_toggles(client)
    await client.set_aux(0, True)
    assert [parse_frame(f).item for f in transport.written] == [ToggleItem.AUX_1]
    assert client.state.is_aux_on(0)
    assert client.pending_on(ToggleItem.AUX_1) is None

    await client.set_aux(0, True)  # already on in the status
    assert len(transport.written) == 1


async def test_set_mister_confirms_like_a_light(single_speed_state: SpaState) -> None:
    client, transport = _client_with(single_speed_state)
    _controller_follows_toggles(client)
    await client.set_mister(True)
    assert [parse_frame(f).item for f in transport.written] == [ToggleItem.MISTER]
    status = client.state.status
    assert status is not None
    assert status.mister


def _report(client: SpaClient, **changes: object) -> None:
    """Fold a status frame into the client, as the read loop would."""
    status = client.state.status
    assert status is not None
    client._state = client._state.with_status(replace(status, **changes))  # type: ignore[arg-type]
    client._status_count += 1
    client._status_event.set()


@contextlib.asynccontextmanager
async def _status_stream(client: SpaClient) -> AsyncIterator[None]:
    """Keep status frames coming, as a live controller does every ~300 ms."""

    async def tick() -> None:
        # Paced by yielding, not by sleeping: Windows timers tick at ~15 ms,
        # far coarser than the shortened test timeouts.
        while True:
            await asyncio.sleep(0)
            _report(client)

    task = asyncio.create_task(tick())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def _flip(status: StatusUpdate, item: ToggleItem) -> dict[str, object]:
    """The status fields a controller changes when it applies `item`."""
    if item in (ToggleItem.LIGHT_1, ToggleItem.LIGHT_2):
        lights = list(status.lights)
        lights[item - ToggleItem.LIGHT_1] = not lights[item - ToggleItem.LIGHT_1]
        return {"lights": tuple(lights)}
    if item in (ToggleItem.AUX_1, ToggleItem.AUX_2):
        aux = list(status.aux)
        aux[item - ToggleItem.AUX_1] = not aux[item - ToggleItem.AUX_1]
        return {"aux": tuple(aux)}
    if item is ToggleItem.MISTER:
        return {"mister": not status.mister}
    raise AssertionError(f"unexpected toggle {item!r}")


def _controller_follows_toggles(
    client: SpaClient, *, drop: int = 0, delay: float = 0.0
) -> None:
    """Apply every toggle sent, except the first `drop` (lost to collisions),
    reporting the result `delay` seconds later."""
    original_send = client._send
    seen = 0

    def apply(item: ToggleItem) -> None:
        status = client.state.status
        assert status is not None
        _report(client, **_flip(status, item))

    async def send_and_apply(frame: bytes) -> None:
        nonlocal seen
        await original_send(frame)
        seen += 1
        if seen <= drop:
            return
        item = parse_frame(frame).item
        if delay:
            asyncio.get_running_loop().call_later(delay, apply, item)
        else:
            apply(item)

    client._send = send_and_apply  # type: ignore[method-assign]


def _hold_frame(mode: int, flags: int = 0) -> bytes:
    payload = bytes([mode, flags]) + STATUS_IDLE[7:-2]
    return build_frame(STATUS_IDLE[2], STATUS_IDLE[3:5], payload)


@pytest.mark.parametrize(
    ("mode", "flags", "expected"),
    [
        (0x00, 0x00, False),
        (0x00, 0x03, False),
        (0x05, 0x00, True),
        (0x01, 0x00, None),
        (0x00, 0x01, None),
        (0x00, 0x02, None),
        (0x14, 0x00, None),
        (0x17, 0x00, None),
    ],
)
async def test_hold_state_decodes_controller_modes(
    single_speed_state: SpaState, mode: int, flags: int, expected: bool | None
) -> None:
    client, transport = _client_with(single_speed_state)
    assert client.hold_state is None
    client._handle(_hold_frame(mode, flags))
    assert client.hold_state is expected
    assert client.state.status.hold is (expected is True)
    if expected is None:
        with pytest.raises(HoldCommandError, match="no current HOLD or normal status"):
            await client.set_hold(True)
        assert not transport.written


async def test_hold_toggles_both_ways_only_when_state_differs(
    single_speed_state: SpaState, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, transport = _client_with(single_speed_state)
    client._handle(_hold_frame(0x00))
    write = transport.write

    async def write_and_confirm(frame: bytes) -> None:
        await write(frame)
        assert parse_frame(frame).item is ToggleItem.HOLD
        client._handle(_hold_frame(0x00 if client.hold_state else 0x05))

    monkeypatch.setattr(transport, "write", write_and_confirm)
    for desired in (True, True, False, False):
        await client.set_hold(desired)
        assert client.hold_state is desired
    assert len(transport.written) == 2


@pytest.mark.parametrize("already_reached", [False, True])
async def test_hold_rechecks_status_and_retries_only_a_definitely_unsent_frame(
    single_speed_state: SpaState,
    monkeypatch: pytest.MonkeyPatch,
    already_reached: bool,
) -> None:
    client, transport = _client_with(single_speed_state)
    client._handle(_hold_frame(0x00))
    write = transport.write
    attempts = 0

    async def reject_before_writing(frame: bytes) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            client._handle(_hold_frame(0x05 if already_reached else 0x00))
            raise FrameNotSentError("stream rejected frame before write")
        await write(frame)
        client._handle(_hold_frame(0x05))

    monkeypatch.setattr(transport, "write", reject_before_writing)
    await client.set_hold(True)
    assert attempts == (1 if already_reached else 2)
    assert len(transport.written) == (0 if already_reached else 1)
    assert client.hold_state is True


@pytest.mark.parametrize("status_resumes", [False, True])
async def test_hold_stops_when_a_rejected_frame_cannot_be_retried(
    single_speed_state: SpaState, monkeypatch: pytest.MonkeyPatch, status_resumes: bool
) -> None:
    client, transport = _client_with(single_speed_state)
    client._handle(_hold_frame(0x00))
    attempts = 0

    async def reject(frame: bytes) -> None:
        nonlocal attempts
        attempts += 1
        if status_resumes:
            client._handle(_hold_frame(0x00))
        raise FrameNotSentError("stream rejected frame before write")

    monkeypatch.setattr("balboa.client.STALE_AFTER", 0.02)
    monkeypatch.setattr(transport, "write", reject)
    with pytest.raises(HoldCommandError, match="could not be sent"):
        await client.set_hold(True)
    assert attempts == (2 if status_resumes else 1)
    assert not transport.written


@pytest.mark.parametrize("write_fails_after_handoff", [False, True])
async def test_hold_does_not_retry_an_ambiguous_toggle(
    single_speed_state: SpaState,
    monkeypatch: pytest.MonkeyPatch,
    write_fails_after_handoff: bool,
) -> None:
    client, transport = _client_with(single_speed_state)
    client._handle(_hold_frame(0x05))
    write = transport.write

    async def write_without_confirmation(frame: bytes) -> None:
        await write(frame)
        for _ in range(TOGGLE_LOST_AFTER_STATUSES + 1):
            client._handle(_hold_frame(0x05))
        with pytest.raises(HoldCommandError, match="already in progress"):
            await client.set_hold(False)
        if write_fails_after_handoff:
            raise ConnectionError("stream disconnected after write")

    monkeypatch.setattr("balboa.client.TOGGLE_CONFIRM_TIMEOUT", 0.02)
    monkeypatch.setattr(transport, "write", write_without_confirmation)
    with pytest.raises(HoldCommandError, match="did not confirm"):
        await client.set_hold(False)
    for desired in (False, True):
        with pytest.raises(
            HoldCommandError, match="previous HOLD command is unconfirmed"
        ):
            await client.set_hold(desired)
    assert client.hold_state is True
    assert len(transport.written) == 1

    # A late controller report resolves the uncertainty without a resend.
    client._handle(_hold_frame(0x00))
    await client.set_hold(False)
    assert client.hold_state is False
    assert len(transport.written) == 1


async def test_hold_does_not_confirm_a_pending_command_from_a_new_connection(
    single_speed_state: SpaState, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, transport = _client_with(single_speed_state)
    client._handle(_hold_frame(0x00))
    write = transport.write

    async def write_then_reconnect(frame: bytes) -> None:
        await write(frame)
        client._start_tasks()
        client._handle(_hold_frame(0x05))

    monkeypatch.setattr(transport, "write", write_then_reconnect)
    try:
        with pytest.raises(HoldCommandError, match="connection changed"):
            await client.set_hold(True)
        assert client.hold_state is True
        assert len(transport.written) == 1
    finally:
        await client.disconnect()


async def test_hold_requires_recent_status_even_if_the_link_is_available(
    single_speed_state: SpaState,
) -> None:
    client, transport = _client_with(single_speed_state)
    client._handle(_hold_frame(0x00))
    client._last_frame_at = client._last_status_at
    client._last_status_at -= 60
    assert client.available
    assert client.hold_state is None
    with pytest.raises(HoldCommandError, match="no current HOLD or normal status"):
        await client.set_hold(True)
    assert not transport.written


async def test_hold_rejects_status_from_before_reconnection(
    single_speed_state: SpaState,
) -> None:
    client, transport = _client_with(single_speed_state)
    client._handle(_hold_frame(0x00))
    client._start_tasks()
    try:
        assert client.hold_state is None
        with pytest.raises(HoldCommandError, match="no current HOLD or normal status"):
            await client.set_hold(True)
        assert not transport.written
    finally:
        await client.disconnect()


async def test_set_light_retries_a_lost_toggle(single_speed_state: SpaState) -> None:
    """Issue: toggling the light "sometimes the command is dropped". A toggle
    lost to a bus collision used to be the end of it."""
    client, transport = _client_with(single_speed_state)
    _controller_follows_toggles(client, drop=1)

    async with _status_stream(client):
        await client.set_light(0, True)

    assert [parse_frame(f).item for f in transport.written] == [ToggleItem.LIGHT_1] * 2
    assert client.state.is_light_on(0)
    assert client.pending_on(ToggleItem.LIGHT_1) is None


async def test_set_light_waits_for_a_late_status_instead_of_toggling_again(
    single_speed_state: SpaState,
) -> None:
    """The first statuses after a toggle can still show the old state (a
    gateway may have buffered them). Judging by those, as the pump loop does,
    would send a second toggle -- and for an on/off item that switches the
    light straight back off."""
    client, transport = _client_with(single_speed_state)
    original_send = client._send

    async def report_late(frame: bytes) -> None:
        await original_send(frame)

        async def controller() -> None:
            for _ in range(TOGGLE_LOST_AFTER_STATUSES - 1):
                await asyncio.sleep(0)
                _report(client)  # still carrying the old state
            await asyncio.sleep(0)
            _report(client, lights=(True, False))

        asyncio.get_running_loop().create_task(controller())

    client._send = report_late  # type: ignore[method-assign]
    await client.set_light(0, True)

    assert len(transport.written) == 1
    assert client.state.is_light_on(0)


async def test_set_light_shows_the_requested_state_while_in_flight(
    single_speed_state: SpaState,
) -> None:
    client, _transport = _client_with(single_speed_state)
    notified = 0

    def listener() -> None:
        nonlocal notified
        notified += 1

    client.subscribe(listener)
    task = asyncio.create_task(client.set_light(0, True))
    await asyncio.sleep(0)
    assert client.pending_on(ToggleItem.LIGHT_1) is True
    assert notified == 1

    await task
    # never confirmed: the pending value must not mask that forever
    assert client.pending_on(ToggleItem.LIGHT_1) is None
    assert notified == 2


async def test_set_light_gives_up_after_the_limit(
    single_speed_state: SpaState, caplog: pytest.LogCaptureFixture
) -> None:
    """Every toggle lost, while the controller keeps reporting: resend each."""
    client, transport = _client_with(single_speed_state)
    async with _status_stream(client):
        await client.set_light(0, True)
    assert len(transport.written) == TOGGLE_LIMIT
    assert "did not switch on" in caplog.text
    assert client.pending_on(ToggleItem.LIGHT_1) is None


async def test_set_light_never_resends_into_a_silent_bus(
    single_speed_state: SpaState, caplog: pytest.LogCaptureFixture
) -> None:
    """No status since the toggle means no evidence it was lost -- it may just
    be reported late. A resend then could switch the light straight back."""
    client, transport = _client_with(single_speed_state)
    await client.set_light(0, True)
    assert len(transport.written) == 1
    assert "did not switch on" in caplog.text
    assert client.pending_on(ToggleItem.LIGHT_1) is None


async def test_repeated_presses_send_one_toggle(single_speed_state: SpaState) -> None:
    """A second press while the first is still in flight must not send a
    toggle of its own against the old state -- that cancelled the first."""
    client, transport = _client_with(single_speed_state)
    _controller_follows_toggles(client, delay=0.01)
    await asyncio.gather(client.set_light(0, True), client.set_light(0, True))

    assert len(transport.written) == 1
    assert client.state.is_light_on(0)


async def test_newest_request_wins(single_speed_state: SpaState) -> None:
    """On, then off before the first is confirmed: the light ends up off."""
    client, transport = _client_with(single_speed_state)
    _controller_follows_toggles(client, delay=0.01)

    first = asyncio.create_task(client.set_light(0, True))
    await asyncio.sleep(0)
    assert client.pending_on(ToggleItem.LIGHT_1) is True
    second = asyncio.create_task(client.set_light(0, False))
    await asyncio.sleep(0)
    assert client.pending_on(ToggleItem.LIGHT_1) is False
    await asyncio.gather(first, second)

    assert not client.state.is_light_on(0)
    assert client.pending_on(ToggleItem.LIGHT_1) is None
    assert len(transport.written) == 2


async def test_superseded_request_stops_retrying(single_speed_state: SpaState) -> None:
    """An older call must not keep toggling once a newer one has taken over."""
    client, transport = _client_with(single_speed_state)

    first = asyncio.create_task(client.set_light(0, True))  # never confirmed
    await asyncio.sleep(0)
    await client.set_light(0, False)  # already off: nothing more to send
    await first

    assert len(transport.written) == 1
    assert client.pending_on(ToggleItem.LIGHT_1) is None


async def test_single_speed_pump_switches_on_with_one_toggle(
    single_speed_state: SpaState,
) -> None:
    client, transport = _client_with(single_speed_state)
    await client.set_pump(0, 1)
    # It never sees the state change, so it retries up to the limit; what
    # matters is that it stops and only ever sends pump toggles.
    assert transport.written
    assert all(
        parse_frame(frame).item is ToggleItem.PUMP_1 for frame in transport.written
    )
    assert len(transport.written) <= TOGGLE_LIMIT


async def test_pump_toggling_stops_once_the_state_matches(
    two_speed_state: SpaState,
) -> None:
    """Feed the reported state back so the loop can terminate early."""
    client, _transport = _client_with(two_speed_state)

    original_send = client._send
    step = 0

    async def send_and_advance(frame: bytes) -> None:
        nonlocal step
        await original_send(frame)
        step += 1
        # emulate the controller reporting the next speed
        status = client.state.status
        assert status is not None
        client._state = client._state.with_status(
            replace(status, pumps=(step, 0, 0, 0, 0, 0))
        )

    client._send = send_and_advance  # type: ignore[method-assign]
    await client.set_pump(0, 2)
    assert step == 2, "two toggles to reach speed 2"


async def test_blower_requires_hardware(single_speed_state: SpaState) -> None:
    state = SpaState(
        status=single_speed_state.status,
        hardware=ControlConfiguration2(
            channel=0x0A,
            raw=b"",
            pumps=(0,) * 6,
            lights=(False, False),
            aux=(False, False),
            blower_speeds=0,
            circulation_pump=False,
            mister=False,
        ),
    )
    client, _ = _client_with(state)
    with pytest.raises(ValueError, match="no blower"):
        await client.set_blower(1)


async def test_blower_off_when_already_off(single_speed_state: SpaState) -> None:
    client, transport = _client_with(single_speed_state)
    before = len(transport.written)
    await client.set_blower(0)
    assert len(transport.written) == before


async def test_set_heat_mode_sends_toggles(single_speed_state: SpaState) -> None:
    client, transport = _client_with(single_speed_state)
    await client.set_heat_mode(HeatMode.REST)
    assert transport.written
    assert all(
        parse_frame(frame).item is ToggleItem.HEATING_MODE for frame in transport.written
    )


async def test_set_heat_mode_noop_when_already_there(
    single_speed_state: SpaState,
) -> None:
    client, transport = _client_with(single_speed_state)
    before = len(transport.written)
    await client.set_heat_mode(HeatMode.READY)  # the status says READY
    assert len(transport.written) == before


async def test_set_temperature_range_noop_when_already_there(
    single_speed_state: SpaState,
) -> None:
    client, transport = _client_with(single_speed_state)
    before = len(transport.written)
    await client.set_temperature_range(TemperatureRange.HIGH)
    assert len(transport.written) == before


async def test_set_temperature_range_toggles(single_speed_state: SpaState) -> None:
    client, transport = _client_with(single_speed_state)
    await client.set_temperature_range(TemperatureRange.LOW)
    assert all(
        parse_frame(frame).item is ToggleItem.TEMPERATURE_RANGE
        for frame in transport.written
    )


async def test_send_survives_a_dead_connection(single_speed_state: SpaState) -> None:
    """A failed write must be logged, not raised into the entity layer."""
    client, transport = _client_with(single_speed_state)
    transport._connected = False
    await client.toggle_item(ToggleItem.SOAK)  # must not raise


async def test_temperature_step_fahrenheit() -> None:
    status = parse_frame(STATUS_IDLE)
    assert isinstance(status, StatusUpdate)
    fahrenheit = replace(status, temperature_unit=TemperatureUnit.FAHRENHEIT)
    client, _ = _client_with(SpaState(status=fahrenheit))
    assert client.temperature_step == 1.0
    assert client.temperature_unit is TemperatureUnit.FAHRENHEIT


async def test_apply_manual_hardware_fills_in_a_missing_descriptor() -> None:
    client, _ = _client_with(SpaState(status=parse_frame(STATUS_IDLE)))
    assert client.state.hardware is None

    guess = ControlConfiguration2(
        channel=0,
        raw=b"",
        pumps=(1, 0, 0, 0, 0, 0),
        lights=(False, False),
        aux=(False, False),
        blower_speeds=0,
        circulation_pump=False,
        mister=False,
    )
    client.apply_manual_hardware(guess)
    assert client.state.hardware is guess


async def test_apply_manual_hardware_never_overrides_the_real_thing(
    single_speed_state: SpaState,
) -> None:
    """A guess must not clobber hardware the controller actually reported."""
    client, _ = _client_with(single_speed_state)
    real = client.state.hardware
    assert real is not None

    guess = ControlConfiguration2(
        channel=0,
        raw=b"",
        pumps=(1,) * 6,
        lights=(True, True),
        aux=(True, True),
        blower_speeds=1,
        circulation_pump=True,
        mister=True,
    )
    client.apply_manual_hardware(guess)
    assert client.state.hardware is real
