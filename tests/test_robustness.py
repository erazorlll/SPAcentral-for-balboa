"""Lost, late and interrupted exchanges, against a spa that keeps its own state."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from pathlib import Path

import balboa.client as client_module
import pytest
from balboa import FrameReader, SpaClient, StatusUpdate, ToggleItem, parse_frame
from balboa.const import SpaMode
from balboa.framing import build_frame, checksum
from balboa.messages import ControlConfiguration2, FaultLogEntry, FilterCycles
from balboa.state import SpaState
from balboa.transport import TcpTransport, Transport

BEAT = 0.01
FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"


class FakeSpa(Transport):
    """Reports a status every `BEAT`, `lag` statuses behind its real state."""

    def __init__(self, status: bytes, *, lag: int = 0) -> None:
        self.description = "fake"
        self.lag = lag
        self.silent = False
        self.accepts = True
        self.echo = False
        self.reports = True
        self.mode = SpaMode.RUNNING
        self.target = status[20]
        self.light = False
        self.pump = 0
        self.toggles = 0
        self.connects = 0
        self.cycles = bytes([8, 0, 1, 0, 0x80 | 20, 0, 1, 0])
        self.lose: Callable[[bytes], bool] = lambda frame: False
        self.answer_delay = 0.0
        self._status = status
        self._history: list[bytes] = []
        self._queue: asyncio.Queue[bytes] = asyncio.Queue()
        self._open = False
        self._beat: asyncio.Task[None] | None = None

    @property
    def connected(self) -> bool:
        return self._open

    async def connect(self) -> None:
        self.connects += 1
        if not self.accepts:
            raise ConnectionError("refused")
        self._open = True
        self._queue = asyncio.Queue()
        if self._beat is None:
            self._beat = asyncio.create_task(self._run())

    async def close(self) -> None:
        self._open = False
        self._queue.put_nowait(b"")

    async def stop(self) -> None:
        if self._beat is not None:
            self._beat.cancel()

    async def read(self) -> bytes:
        return await self._queue.get()

    def _emit(self, frame: bytes) -> None:
        if self._open and not self.silent:
            self._queue.put_nowait(frame)

    async def _run(self) -> None:
        while True:
            data = bytearray(self._status)
            data[0] = self.mode
            data[20] = self.target
            data[14] = 0x03 if self.light else 0
            data[11] = self.pump
            self._history.append(build_frame(0xFF, b"\xaf\x13", bytes(data)))
            if self.reports:
                self._emit(self._history[max(0, len(self._history) - 1 - self.lag)])
            else:
                self._emit(build_frame(0x10, b"\xbf\x06", b""))  # "ready to send"
            await asyncio.sleep(BEAT)

    async def write(self, data: bytes) -> None:
        if not self._open:
            raise ConnectionError("not connected")
        if self.echo:
            self._emit(data)
        kind, payload = data[3:5].hex(), data[5:-2]
        if self.lose(data):
            return
        if kind == "bf11":
            self.toggles += 1
            if payload[0] == ToggleItem.LIGHT_1.value:
                self.light = not self.light
            elif payload[0] == ToggleItem.PUMP_1.value:
                self.pump = 0 if self.pump else 2
        elif kind == "bf20":
            self.target = payload[0]
        elif kind == "bf23":
            self.cycles = bytes(payload)
        elif kind == "bf22" and payload[0] == 1:
            answer = build_frame(0x0A, b"\xbf\x23", self.cycles)
            asyncio.get_running_loop().call_later(self.answer_delay, self._emit, answer)
        elif kind == "bf22" and payload[0] == 0:
            self._emit(build_frame(0x0A, b"\xbf\x2e", bytes([1, 0, 1, 0, 0, 0])))


@pytest.fixture(autouse=True)
def _timings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_module, "TOGGLE_CONFIRM_TIMEOUT", 0.1)
    monkeypatch.setattr(client_module, "TOGGLE_LOST_AFTER_SECONDS", 0.06)
    monkeypatch.setattr(client_module, "FILTER_CYCLES_CONFIRM_TIMEOUT", 0.05)


@pytest.fixture
def status(capture_idle: bytes) -> bytes:
    for frame in FrameReader().feed(capture_idle):
        if isinstance(parse_frame(frame), StatusUpdate):
            return bytes(frame[5:-2])
    raise AssertionError("no status in the capture")


@contextlib.asynccontextmanager
async def _running(spa: FakeSpa):  # type: ignore[no-untyped-def]
    client = SpaClient(spa)
    try:
        assert await client.connect()
        yield client
    finally:
        await client.disconnect()
        await spa.stop()


async def _until(condition: Callable[[], bool], limit: float = 2.0) -> None:
    async with asyncio.timeout(limit):
        while True:
            if condition():
                return
            await asyncio.sleep(0)


# ── Connection ────────────────────────────────────────────────────────────────


@pytest.fixture
def fast_monitor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_module, "MONITOR_INTERVAL", 0.005)
    monkeypatch.setattr(client_module, "RECONNECT_AFTER", 0.05)
    monkeypatch.setattr(client_module, "INITIAL_BACKOFF", 0.02)
    monkeypatch.setattr(client_module, "MAX_BACKOFF", 1.0)
    monkeypatch.setattr(client_module, "uniform", lambda low, high: 0.0)


@pytest.mark.usefixtures("fast_monitor")
async def test_a_silent_gateway_is_not_available_after_a_reconnect(
    status: bytes,
) -> None:
    async with _running(spa := FakeSpa(status)) as client:
        spa.silent = True
        await _until(lambda: spa.connects >= 2)
        assert client.connected
        assert not client.available
        spa.silent = False
        await asyncio.sleep(3 * BEAT)
        assert client.available


@pytest.mark.usefixtures("fast_monitor")
@pytest.mark.parametrize("echo", [False, True])
async def test_frames_without_a_status_do_not_make_the_spa_available(
    status: bytes, monkeypatch: pytest.MonkeyPatch, echo: bool
) -> None:
    """Bus traffic, or an adapter returning our own requests, is not the spa."""
    monkeypatch.setattr(client_module, "STALE_AFTER", 0.1)
    async with _running(spa := FakeSpa(status)) as client:
        spa.reports = False
        spa.echo = echo
        await asyncio.sleep(0.15)
        assert client.connected
        assert not client.available
        await spa.close()
        await _until(lambda: spa.connects == 2 and client.frames_read > 0)
        await asyncio.sleep(5 * BEAT)
        assert client.connected
        assert not client.available
        spa.reports = True
        await _until(lambda: client.available)


@pytest.mark.usefixtures("fast_monitor")
async def test_the_backoff_grows_until_data_arrives(status: bytes) -> None:
    async with _running(spa := FakeSpa(status)) as client:
        spa.silent = True
        await asyncio.sleep(1.2)
        # 50 ms of silence plus a doubling delay: 20, 40, 80, 160, 320 ms.
        assert 3 <= spa.connects - 1 <= 6
        spa.silent = False
        await _until(lambda: client.available, 3)
        await asyncio.sleep(0.3)  # let the monitor finish the new handshake
        before = spa.connects
        await spa.close()
        # Back to the first delay.
        await _until(lambda: spa.connects > before, 0.3)


async def test_an_outage_of_any_length_ends_in_a_reconnect(
    status: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2**1024 no longer fits a float: that ended the loop after 17 hours."""
    monkeypatch.setattr(client_module, "MONITOR_INTERVAL", 0)
    monkeypatch.setattr(client_module, "MAX_BACKOFF", 0)
    async with _running(spa := FakeSpa(status)) as client:
        spa.accepts = False
        await spa.close()
        await _until(lambda: spa.connects > 1100, 20)
        spa.accepts = True
        await _until(lambda: client.available)


@pytest.mark.usefixtures("fast_monitor")
async def test_a_failing_monitor_neither_dies_nor_floods_the_log(
    status: bytes, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_module, "MAX_BACKOFF", 0.1)
    async with _running(spa := FakeSpa(status)) as client:

        def broken(now: float) -> bool:
            raise RuntimeError("boom")

        monkeypatch.setattr(client, "_refresh_water_temperature", broken)
        # Status handling uses it as well; only the monitor is under test.
        spa.silent = True
        await asyncio.sleep(0.45)
        failures = [r for r in caplog.records if "monitor failed" in r.message]
        assert 2 <= len(failures) <= 5


async def test_reading_the_fault_log_does_not_delay_the_monitor(
    status: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_module, "MONITOR_INTERVAL", 0.01)
    monkeypatch.setattr(client_module, "STALE_AFTER", 0.1)
    async with _running(spa := FakeSpa(status)) as client:
        await asyncio.gather(client._fault_task, return_exceptions=True)
        monkeypatch.setattr(client_module, "REQUEST_INTERVAL", 0.05)  # 1.2 s in all
        seen: list[bool] = []
        client._last_fault_request = float("-inf")
        await asyncio.sleep(0.05)
        client.subscribe(lambda: seen.append(client.available))
        spa.silent = True
        await asyncio.sleep(0.4)
        assert False in seen


async def test_cancelling_disconnect_is_not_swallowed(status: bytes) -> None:
    spa = FakeSpa(status)
    client = SpaClient(spa)
    assert await client.connect()

    async def stubborn() -> None:
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            await asyncio.sleep(0.05)
            raise

    client._fault_task = asyncio.create_task(stubborn())
    await asyncio.sleep(0)
    task = asyncio.create_task(client.disconnect())
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not spa.connected
    await spa.stop()


async def test_cancelling_a_hanging_close_is_not_swallowed() -> None:
    class HangingWriter:
        def close(self) -> None: ...

        def is_closing(self) -> bool:
            return False

        async def wait_closed(self) -> None:
            await asyncio.sleep(10)

    transport = TcpTransport("127.0.0.1", 1)
    transport._writer = HangingWriter()  # type: ignore[assignment]
    task = asyncio.create_task(transport.close())
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not transport.connected


# ── Filter cycles ─────────────────────────────────────────────────────────────


def _longer(cycles: FilterCycles) -> FilterCycles:
    return cycles.with_duration(1, 120)


async def test_an_unconfirmed_filter_change_is_an_error(status: bytes) -> None:
    async with _running(spa := FakeSpa(status)) as client:
        spa.lose = lambda frame: frame[3:5].hex() == "bf23"
        with pytest.raises(TimeoutError):
            await client.change_filter_cycles(_longer)


async def test_an_adapter_echo_is_not_a_confirmation(status: bytes) -> None:
    """Some RS-485 adapters return what they send. A write looks exactly like
    the controller's answer, so a lost one must not pass for confirmed."""
    async with _running(spa := FakeSpa(status)) as client:
        spa.echo = True
        writes: list[bytes] = []

        def lose_the_first_write(frame: bytes) -> bool:
            if frame[3:5].hex() == "bf23":
                writes.append(frame)
                return len(writes) == 1
            return False

        spa.lose = lose_the_first_write
        await client.change_filter_cycles(_longer)
        assert spa.cycles[2] == 2


async def test_the_echo_of_a_cancelled_write_is_not_an_answer(
    status: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _running(spa := FakeSpa(status)) as client:
        monkeypatch.setattr(client_module, "REQUEST_INTERVAL", 0.08)
        monkeypatch.setattr(client_module, "FILTER_CYCLES_CONFIRM_TIMEOUT", 0.4)
        writes: list[bytes] = []

        def lose_the_first_write(frame: bytes) -> bool:
            if frame[3:5].hex() != "bf23":
                return False
            writes.append(frame)
            if len(writes) == 1:  # the adapter returns it a moment later
                asyncio.get_running_loop().call_later(0.02, spa._emit, frame)
                return True
            return False

        spa.lose = lose_the_first_write
        spa.answer_delay = 0.15  # later than the echo
        call = asyncio.create_task(client.change_filter_cycles(_longer))
        await _until(lambda: bool(writes))
        call.cancel()
        await asyncio.gather(call, return_exceptions=True)
        await client.change_filter_cycles(_longer)
        assert spa.cycles[2] == 2


async def test_answers_later_than_the_timeout_still_converge(status: bytes) -> None:
    async with _running(spa := FakeSpa(status)) as client:
        spa.answer_delay = 0.07  # the timeout is 0.05
        await asyncio.gather(
            client.change_filter_cycles(_longer),
            client.change_filter_cycles(lambda c: c.with_start(2, 22, 0)),
        )
        assert spa.cycles[2] == 2
        assert spa.cycles[4] & 0x7F == 22


async def test_a_cancelled_filter_change_releases_the_lock(status: bytes) -> None:
    async with _running(spa := FakeSpa(status)) as client:
        spa.answer_delay = 0.02
        task = asyncio.create_task(client.change_filter_cycles(_longer))
        await asyncio.sleep(0.005)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        async with asyncio.timeout(1):
            await client.change_filter_cycles(lambda c: c.with_start(2, 22, 0))
        assert spa.cycles[4] & 0x7F == 22


async def test_filter_changes_fail_at_once_without_a_link(status: bytes) -> None:
    async with _running(spa := FakeSpa(status)) as client:
        spa.accepts = False
        await spa.close()
        async with asyncio.timeout(0.04):  # less than a single lost answer takes
            for _ in range(5):
                with pytest.raises(TimeoutError, match="not answering"):
                    await client.change_filter_cycles(_longer)


async def test_filter_changes_do_not_queue_up_on_a_silent_link(
    status: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_module, "STALE_AFTER", 0.1)
    async with _running(spa := FakeSpa(status)) as client:
        spa.silent = True
        started = asyncio.get_running_loop().time()
        results = await asyncio.gather(
            *(client.change_filter_cycles(_longer) for _ in range(5)),
            return_exceptions=True,
        )
        assert all(isinstance(result, TimeoutError) for result in results)
        # One call alone would try for 0.35 s.
        assert asyncio.get_running_loop().time() - started < 0.35


# ── Toggles ───────────────────────────────────────────────────────────────────


async def _cancelled(call: Callable[[], object], spa: FakeSpa) -> None:
    """Run `call` until its first toggle is out, then cancel it."""
    before = spa.toggles
    task = asyncio.ensure_future(call())  # type: ignore[arg-type]
    await _until(lambda: spa.toggles > before)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


async def _wait_then_cancel(call: Callable[[], object]) -> None:
    task = asyncio.ensure_future(call())  # type: ignore[arg-type]
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_a_cancelled_light_press_is_not_sent_twice(status: bytes) -> None:
    async with _running(spa := FakeSpa(status, lag=2)) as client:
        await _cancelled(lambda: client.set_light(0, True), spa)
        await client.set_light(0, True)
        await asyncio.sleep(5 * BEAT)
        assert spa.light
        assert spa.toggles == 1


async def test_off_after_a_cancelled_on_ends_off(status: bytes) -> None:
    async with _running(spa := FakeSpa(status, lag=2)) as client:
        await _cancelled(lambda: client.set_light(0, True), spa)
        await client.set_light(0, False)
        await asyncio.sleep(5 * BEAT)
        assert not spa.light
        assert not client.state.is_light_on(0)


async def test_a_cancelled_pump_call_is_not_sent_twice(status: bytes) -> None:
    async with _running(spa := FakeSpa(status, lag=2)) as client:
        await _cancelled(lambda: client.set_pump(0, 1), spa)
        await client.set_pump(0, 1)
        await asyncio.sleep(5 * BEAT)
        assert spa.pump
        assert spa.toggles == 1


async def test_a_lost_toggle_is_still_resent_by_the_next_call(status: bytes) -> None:
    async with _running(spa := FakeSpa(status)) as client:
        lost: list[bytes] = []

        def lose_the_first(frame: bytes) -> bool:
            if frame[3:5].hex() == "bf11" and not lost:
                lost.append(frame)
                return True
            return False

        spa.lose = lose_the_first
        task = asyncio.create_task(client.set_light(0, True))
        await _until(lambda: bool(lost))
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await client.set_light(0, True)
        assert spa.light
        assert spa.toggles == 1


async def test_cancelling_the_newer_call_leaves_the_older_one_in_charge(
    status: bytes,
) -> None:
    async with _running(spa := FakeSpa(status, lag=1)) as client:
        lost: list[bytes] = []

        def lose_the_first(frame: bytes) -> bool:
            if frame[3:5].hex() == "bf11" and not lost:
                lost.append(frame)
                return True
            return False

        spa.lose = lose_the_first
        older = asyncio.create_task(client.set_light(0, True))
        await _until(lambda: bool(lost))
        await _wait_then_cancel(lambda: client.set_light(0, False))
        assert client.pending_on(ToggleItem.LIGHT_1) is True
        await older
        assert spa.light
        assert client.pending_on(ToggleItem.LIGHT_1) is None


async def test_a_toggle_survives_a_reconnect(
    status: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The link drops right after the toggle: it must not be sent again."""
    monkeypatch.setattr(client_module, "MONITOR_INTERVAL", 0.01)
    monkeypatch.setattr(client_module, "INITIAL_BACKOFF", 0.02)
    async with _running(spa := FakeSpa(status)) as client:
        call = asyncio.create_task(client.set_light(0, True))
        await _until(lambda: spa.toggles > 0)
        await spa.close()
        await call
        assert spa.connects == 2
        assert spa.light
        assert spa.toggles == 1


@pytest.mark.usefixtures("fast_monitor")
async def test_no_toggle_on_a_state_from_before_an_outage(status: bytes) -> None:
    """Someone switched the light on at the panel while the link was down."""
    async with _running(spa := FakeSpa(status)) as client:
        spa.reports = False
        await spa.close()
        spa.light = True
        await _until(lambda: spa.connects == 2 and spa.connected)
        await asyncio.sleep(3 * BEAT)
        assert not client.state.is_light_on(0)
        call = asyncio.create_task(client.set_light(0, True))
        await asyncio.sleep(3 * BEAT)
        spa.reports = True
        await call
        assert spa.light
        assert spa.toggles == 0


async def test_a_silent_bus_does_not_block_a_switch_for_longer_than_before(
    status: bytes,
) -> None:
    async with _running(spa := FakeSpa(status)) as client:
        spa.silent = True
        started = asyncio.get_running_loop().time()
        await client.set_light(0, True)
        # Four waits of 0.1 s, with room for a coarse timer.
        assert asyncio.get_running_loop().time() - started < 0.6
        assert spa.toggles == 1


async def test_hold_is_not_resent_to_a_spa_that_restarted(status: bytes) -> None:
    async with _running(spa := FakeSpa(status)) as client:
        sent: list[bytes] = []

        def restart(frame: bytes) -> bool:
            if frame[3:5].hex() == "bf11":
                sent.append(frame)
                spa.mode = SpaMode.INITIALIZING
                return True
            return False

        spa.lose = restart
        with pytest.raises(ValueError, match="cannot be switched"):
            await client.set_hold(True)
        assert len(sent) == 1
        assert client.pending_on(ToggleItem.HOLD) is None


# ── Target temperature ────────────────────────────────────────────────────────


@pytest.mark.parametrize("lose_the_last", [False, True])
async def test_going_back_to_the_old_target_before_it_changed(
    status: bytes, lose_the_last: bool
) -> None:
    """Up and down again within the status lag: the last request must win,
    although the status shows that value all along."""
    async with _running(spa := FakeSpa(status, lag=3)) as client:
        before = spa.target
        writes: list[bytes] = []

        def lose(frame: bytes) -> bool:
            if frame[3:5].hex() == "bf20":
                writes.append(frame)
            return lose_the_last and len(writes) == 2

        spa.lose = lose
        up = asyncio.create_task(client.set_target_temperature(before / 2 + 0.5))
        await _until(lambda: len(writes) == 1)
        await client.set_target_temperature(before / 2)
        await up
        assert client.pending_target_temperature is None
        await asyncio.sleep(6 * BEAT)
        assert spa.target == before


# ── Fault log ─────────────────────────────────────────────────────────────────


def _log(count: int, stored: list[tuple[int, int]]) -> SpaState:
    """A full sweep over a log holding `stored` (code, days ago), oldest first."""
    state = SpaState()
    for entry in range(24):
        code, days = stored[entry % len(stored)]
        frame = build_frame(
            0x0A, b"\xbf\x28", bytes([count, entry, code, days, 12, 0, 0, 0, 0, 0])
        )
        message = parse_frame(frame)
        assert isinstance(message, FaultLogEntry)
        state = state.with_fault(message)
    return state


@pytest.mark.parametrize("flag", [0, 0x80])
@pytest.mark.parametrize("stored", [1, 5, 23, 24])
def test_the_newest_fault_of_a_day_wins(stored: int, flag: int) -> None:
    faults = [(16 + i, 0) for i in range(stored)]
    latest = _log(flag | stored, faults).latest_fault
    assert latest is not None
    assert latest.code == faults[-1][0]


def test_the_captured_log_starts_over_after_24_entries() -> None:
    """What `_log_position` relies on, straight from the capture."""
    capture = (FIXTURES / "spa2_faultsweep.bin").read_bytes()
    messages = map(parse_frame, FrameReader().feed(capture))
    faults = {m.entry: m for m in messages if isinstance(m, FaultLogEntry)}
    assert faults[0].counter & 0x7F == 24
    assert faults[24].raw[7:-2] == faults[0].raw[7:-2] != faults[23].raw[7:-2]
    assert faults[25].raw[7:-2] == faults[1].raw[7:-2]


# ── Lights ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("lights", "expected"),
    [(0x01, (True, False)), (0x05, (True, True)), (0x41, (True, True))],
)
def test_the_second_light_is_found(lights: int, expected: tuple[bool, bool]) -> None:
    """0x05 is what pybalboa's captures of two real spas carry."""
    data = bytes([0x06, 0x00, lights, 0x10, 0x00, 0x00])
    message = parse_frame(build_frame(0x0A, b"\xbf\x2e", data))
    assert isinstance(message, ControlConfiguration2)
    assert message.lights == expected


# ── Checksum ──────────────────────────────────────────────────────────────────


def test_the_checksum_table_matches_the_definition() -> None:
    def bit_by_bit(data: bytes) -> int:
        crc = 0x02
        for byte in data:
            crc ^= byte
            for _ in range(8):
                crc = ((crc << 1) ^ 0x07 if crc & 0x80 else crc << 1) & 0xFF
        return crc ^ 0x02

    for first in range(256):
        for second in range(256):
            data = bytes((first, second))
            assert checksum(data) == bit_by_bit(data)
