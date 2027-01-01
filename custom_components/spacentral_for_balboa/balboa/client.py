"""Asynchronous client: connection lifecycle, state assembly, commands."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from random import uniform

from .const import (
    CELSIUS_DIVISOR,
    MAX_FAULT_LOG_ENTRIES,
    MAX_PUMPS,
    HeatMode,
    Notification,
    TemperatureRange,
    TemperatureUnit,
    ToggleItem,
)
from .framing import FrameReader
from .messages import (
    ControlConfiguration,
    ControlConfiguration2,
    FaultLogEntry,
    FilterCycles,
    ModuleConfiguration,
    StatusUpdate,
    UnknownMessage,
    parse_frame,
    request_configuration,
    request_control_configuration,
    request_fault_log,
    set_filter_cycles,
    set_temperature,
    set_temperature_unit,
    set_time,
    toggle,
)
from .state import SpaState
from .transport import Transport
from .water_temperature import WaterTemperature, WaterTemperatureTracker

_LOGGER = logging.getLogger(__name__)

__all__ = ["SpaClient"]

#: Status frames arrive roughly every 300 ms; the largest gap measured on real
#: hardware was 2.0 s. Five seconds is a safe margin that still notices a frozen
#: gateway quickly.
STALE_AFTER = 5.0
#: Give up on the connection entirely after this long without a frame.
RECONNECT_AFTER = 20.0
#: Wait at most this long for the initial configuration exchange.
CONFIGURATION_TIMEOUT = 20.0
#: How often the watchdog checks the frame clock.
MONITOR_INTERVAL = 1.0
#: First reconnect delay; doubles with every failed attempt.
INITIAL_BACKOFF = 1.0
#: Cap of the exponential reconnect backoff.
MAX_BACKOFF = 60.0

#: A toggle advances one step, so reaching a target speed can take several.
#: Each attempt waits for a status frame that arrived *after* the toggle was
#: sent, rather than sleeping a fixed duration -- sending disrupts the bus
#: enough that the next status frame can lag up to 2.0 s, measured against
#: real hardware during our own transmissions. A shorter fixed sleep
#: evaluates the old, pre-toggle state, judges the toggle not to have
#: landed, and sends a second one that cancels the first out -- visible on
#: hardware as the equipment switching on and immediately back off.
TOGGLE_CONFIRM_TIMEOUT = 2.5
TOGGLE_LIMIT = 4
#: An on/off toggle (light, aux, mister) is resent only once this many status
#: frames have arrived after it, all still showing the old state. In the
#: recorded captures the change shows in the first or second status after a
#: panel toggle; two more allow for frames a gateway had already buffered
#: when the toggle went out. Waiting for evidence rather than for a timeout
#: matters for an on/off item: a resend after a toggle that did land, merely
#: reported late, switches the item straight back.
TOGGLE_LOST_AFTER_STATUSES = 4
#: ... and only this long after the toggle, the longest status lag measured.
#: Counting frames alone is not enough: after a stall a gateway can deliver a
#: burst of old ones at once, right behind the toggle.
TOGGLE_LOST_AFTER_SECONDS = 2.0
#: A press this soon after a reminder was cleared cannot be meant for the next
#: one: nobody has had time to read it.
DOUBLE_PRESS_WINDOW = 2.0
#: Spacing between the four configuration requests, so we do not flood the bus.
REQUEST_INTERVAL = 0.2
#: A filter-cycle write's own confirmation request (or its answer) can be lost
#: to a bus collision like any other frame. Without a retry, a lost
#: confirmation left `self._state.filter_cycles` stale forever -- the startup
#: gap-filler only re-requests a *missing* (`None`) value, never a stale one,
#: so the entity kept showing the pre-write time indefinitely. Same reasoning
#: as `TOGGLE_CONFIRM_TIMEOUT`; a separate constant because it is a different
#: message, not because the bus behaves differently for it.
FILTER_CYCLES_CONFIRM_TIMEOUT = 2.5
FILTER_CYCLES_ATTEMPTS = 6
#: `set_time` is a bare command with no protocol acknowledgement, so a frame
#: lost to a bus collision left the spa clock untouched until the next
#: scheduled sync a full hour later -- reported as a time sync that "doesn't
#: update consistently every 60 mins". `set_clock` retries like
#: `set_target_temperature`; same reasoning as `TOGGLE_CONFIRM_TIMEOUT`.
CLOCK_CONFIRM_TIMEOUT = 2.5
CLOCK_WRITE_RETRIES = 4
#: How often to re-read the fault log. It is 24 requests, and faults are rare,
#: so this is deliberately lazy. Re-reading the whole log also fills in
#: whatever the previous pass lost to a bus collision -- three of twenty-six
#: answers went missing in a measured sweep.
FAULT_LOG_INTERVAL = 1800.0
#: How often to re-ask for configuration pieces that never came back.
CONFIGURATION_RETRIES = 4
CONFIGURATION_RETRY_DELAY = 3.0


@dataclass(frozen=True, slots=True, eq=False)
class _ToggleCall:
    """One running call of `SpaClient._toggle_until`, told apart by identity."""

    #: What to show for an on/off item while the call is running.
    pending: bool | None


class SpaClient:
    """Talks to one spa controller.

    Usage::

        client = SpaClient(TcpTransport("10.0.0.9", 8899))
        await client.connect()
        client.subscribe(lambda: print(client.state.status))
    """

    def __init__(self, transport: Transport) -> None:
        self._transport = transport
        self._reader = FrameReader()
        self._state = SpaState()

        self._listeners: list[Callable[[], None]] = []
        self._reader_task: asyncio.Task[None] | None = None
        self._monitor_task: asyncio.Task[None] | None = None
        self._gap_task: asyncio.Task[None] | None = None
        self._fault_task: asyncio.Task[None] | None = None
        self._configured = asyncio.Event()
        self._shutdown = False

        #: Zero until the current link has delivered a frame.
        self._last_frame_at: float = 0.0
        self._link_opened_at: float = 0.0
        #: Likewise for a status, the only frame that carries the spa's state.
        self._last_status_at: float = 0.0
        self._status_count = 0
        self._status_event = asyncio.Event()
        self._filter_cycles_event = asyncio.Event()
        self._last_fault_request: float = 0.0
        self.unknown_messages = 0
        self.link_opened = False
        self._filter_cycles_lock = asyncio.Lock()
        self._filter_cycles_written_at = float("-inf")
        self._water = WaterTemperatureTracker()

        self._pending_target_temperature: float | None = None
        self._target_write_generation = 0
        #: Per raw target, the status count and time of its last write.
        self._target_writes: dict[int, tuple[int, float]] = {}

        # Clearing reminders: see `clear_notification`.
        self._clear_lock = asyncio.Lock()
        #: Status count and time of a clear toggle not yet seen to land.
        self._clear_sent: tuple[int, float] | None = None
        self._reminder_cleared_at = float("-inf")

        # Toggles: see `_toggle_until`.
        self._toggle_locks: dict[ToggleItem, asyncio.Lock] = {}
        #: Per item, the calls still running, newest last: only that one counts.
        self._toggle_calls: dict[ToggleItem, list[_ToggleCall]] = {}
        #: Per item, the last toggle not yet seen to land: the state it was
        #: sent against, the status count and the time.
        self._toggle_sent: dict[ToggleItem, tuple[object, int, float]] = {}

    # ── Properties ───────────────────────────────────────────────────────────

    @property
    def state(self) -> SpaState:
        return self._state

    @property
    def description(self) -> str:
        return self._transport.description

    @property
    def connected(self) -> bool:
        return self._transport.connected

    @property
    def available(self) -> bool:
        """Connected *and* actually receiving the spa's state.

        A gateway can keep the socket open while the serial side has died, and
        an adapter that returns what we send delivers frames without a spa;
        only the status clock reveals that.
        """
        if not self._transport.connected or not self._last_status_at:
            return False
        return time.monotonic() - self._last_status_at < STALE_AFTER

    @property
    def pending_target_temperature(self) -> float | None:
        """The most recently requested target temperature, until confirmed.

        A write can take up to `TOGGLE_CONFIRM_TIMEOUT` to be reflected in a
        status frame, same as a toggle (see `_toggle_until`).
        Exposing the requested value in the meantime keeps the entity from
        flashing back to the last confirmed value while that is in flight;
        `set_target_temperature` clears it once the write is confirmed, or
        once it gives up, so a genuinely dropped write still surfaces as a
        reset rather than being masked forever.
        """
        return self._pending_target_temperature

    def pending_on(self, item: ToggleItem) -> bool | None:
        """The most recently requested on/off state of `item`, until confirmed.

        Same purpose as `pending_target_temperature`: the status frame that
        reflects a toggle can lag up to 2 s behind it, and without this the
        entity would flip back to the old state in the meantime -- inviting
        a second press that sends a second toggle and cancels the first.
        """
        calls = self._toggle_calls.get(item)
        return calls[-1].pending if calls else None

    @property
    def water_temperature_age(self) -> float | None:
        """Seconds since the controller last reported a water temperature."""
        return self._water.reading_age(time.monotonic())

    @property
    def frames_read(self) -> int:
        return self._reader.frames_read

    @property
    def crc_errors(self) -> int:
        return self._reader.crc_errors

    # ── Lifecycle ────────────────────────────────────────────────────────────

    async def connect(self) -> bool:
        """Connect and wait for the configuration. False if that did not work."""
        self._shutdown = False
        self.link_opened = False
        try:
            await self._transport.connect()
        except ConnectionError as err:
            _LOGGER.debug("connect failed: %s", err)
            return False
        self.link_opened = True

        self._start_tasks()
        await self._request_configuration()

        try:
            await asyncio.wait_for(self._configured.wait(), CONFIGURATION_TIMEOUT)
        except TimeoutError:
            if self._state.status is None:
                _LOGGER.warning(
                    "%s: no configuration within %.0fs (status=%s hardware=%s)",
                    self.description,
                    CONFIGURATION_TIMEOUT,
                    self._state.status is not None,
                    self._state.hardware is not None,
                )
                return False
            # Status is flowing but the hardware description never answered,
            # even after _fill_configuration_gaps' retries within this same
            # window -- some controllers (observed: Balboa "SIBP2P"/Colossus
            # boards) never reply to that request at all, not just slowly.
            # Proceeding without it is strictly better than refusing to load:
            # SpaState already answers every hardware-derived accessor safely
            # when `hardware` is None (see state.py), so entities that need it
            # (pumps/lights/aux/blower) simply won't be created this run,
            # while status-derived entities (climate, sensors) work normally.
            _LOGGER.warning(
                "%s: proceeding without hardware configuration after %.0fs -- "
                "pump/light/aux/blower entities will be unavailable until it "
                "arrives on a future reconnect",
                self.description,
                CONFIGURATION_TIMEOUT,
            )

        self._start_fault_sweep()
        return True

    async def disconnect(self) -> None:
        """Stop everything and close the connection."""
        self._shutdown = True
        tasks = (
            self._monitor_task,
            self._reader_task,
            self._gap_task,
            self._fault_task,
        )
        running = [task for task in tasks if task is not None]
        for task in running:
            task.cancel()
        try:
            await asyncio.gather(*running, return_exceptions=True)
        finally:
            self._monitor_task = self._reader_task = None
            self._gap_task = self._fault_task = None
            await self._transport.close()

    def apply_manual_hardware(self, hardware: ControlConfiguration2) -> None:
        """Fill in what the controller never answered, from user-entered counts.

        Meant to be called once, right after `connect()`, when `state.hardware`
        is still `None` -- some controllers (observed: SIBP2P/Colossus boards)
        never answer that request at all. A no-op if hardware is already known,
        so a real answer arriving first, or arriving later through `_handle`,
        always wins over a guess.
        """
        if self._state.hardware is None:
            self._state = self._state.with_hardware(hardware)

    def subscribe(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Register a listener for state changes; returns the unsubscribe hook."""
        self._listeners.append(callback)

        def unsubscribe() -> None:
            if callback in self._listeners:
                self._listeners.remove(callback)

        return unsubscribe

    # ── Commands ─────────────────────────────────────────────────────────────

    async def set_target_temperature(self, temperature: float) -> None:
        """Set the target temperature, confirming it landed like the
        toggle-based setters do (see `_toggle_until`).

        This write is as exposed to a lost/collided frame as any other on
        this bus, but unlike a toggle nothing else would ever notice or
        correct a dropped one -- there is no "wrong state" to toggle out of,
        just a target that silently never moved. Confirmed on hardware as
        the cause of a target temperature "resetting" itself shortly after
        being raised by repeatedly pressing "+".

        A burst of presses each calls this before earlier calls have been
        confirmed. Rather than have every call retry independently and fight
        the newer ones for the bus, each call tags itself with a generation
        number and bails out as soon as a newer call has started -- only the
        final requested value matters, so there is nothing for the older
        calls left to confirm.

        An older call's write may still be on its way, though. Going back to
        the value the status still shows must not count as done then: the
        older write would land afterwards and stay.
        """
        self._target_write_generation += 1
        generation = self._target_write_generation
        self._pending_target_temperature = temperature
        self._notify()

        unit = self.temperature_unit
        divisor = CELSIUS_DIVISOR if unit is TemperatureUnit.CELSIUS else 1.0
        raw = round(temperature * divisor)

        def done() -> bool:
            return self._target_write_generation != generation or (
                self.available
                and self._target_temperature_raw(divisor) == raw
                and all(
                    self._status_caught_up(*sent)
                    for value, sent in self._target_writes.items()
                    if value != raw
                )
            )

        try:
            for _ in range(TOGGLE_LIMIT):
                if done():
                    return
                self._target_writes[raw] = (self._status_count, time.monotonic())
                await self._send(set_temperature(temperature, unit))
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        self._await_status_where(
                            lambda: (
                                done()
                                or self._status_caught_up(*self._target_writes[raw])
                            )
                        ),
                        TOGGLE_CONFIRM_TIMEOUT,
                    )
            if not done():
                _LOGGER.warning(
                    "%s: target temperature write not confirmed after %d attempts",
                    self.description,
                    TOGGLE_LIMIT,
                )
        finally:
            if self._target_write_generation == generation:
                self._pending_target_temperature = None
                self._notify()

    def _target_temperature_raw(self, divisor: float) -> int | None:
        status = self._state.status
        if status is None or status.target_temperature is None:
            return None
        return round(status.target_temperature * divisor)

    async def set_temperature_unit(self, unit: TemperatureUnit) -> None:
        await self._send(set_temperature_unit(unit))

    async def set_clock(self, hour: int, minute: int) -> None:
        """Set the spa clock to `hour:minute`, confirming it landed.

        `set_time` carries no protocol acknowledgement, so a frame lost to a
        bus collision used to leave the clock untouched until the next
        scheduled sync a full hour later -- reported as a time sync that
        "doesn't update consistently every 60 mins". Retries like
        `set_target_temperature`: send, wait for a status frame sent after
        it, check the reported time, repeat.

        The spa clock has minute resolution only, so the write/confirm
        exchange can itself straddle a minute boundary; a reported time one
        minute past the requested one is accepted as confirmation.
        """
        accepted = {(hour, minute), _one_minute_later(hour, minute)}

        def confirmed() -> bool:
            status = self._state.status
            return status is not None and (status.hour, status.minute) in accepted

        for _ in range(CLOCK_WRITE_RETRIES):
            if confirmed():
                return
            status = self._state.status
            sent_at = time.monotonic()
            await self._send(
                set_time(
                    hour,
                    minute,
                    twenty_four_hour=(status.twenty_four_hour_time if status else True),
                )
            )
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    self._await_status_since(sent_at), CLOCK_CONFIRM_TIMEOUT
                )
        if not confirmed():
            _LOGGER.warning(
                "%s: clock write not confirmed after %d attempts",
                self.description,
                CLOCK_WRITE_RETRIES,
            )

    async def request_fault_log(self, entry: int = 0) -> None:
        """Ask for one fault log entry; the answer arrives asynchronously."""
        await self._send(request_fault_log(entry))

    async def read_fault_log(self) -> None:
        """Walk the whole log, one entry at a time.

        Answers are folded in as they arrive, so a lost one simply leaves the
        previous value in place until the next pass.
        """
        for entry in range(MAX_FAULT_LOG_ENTRIES):
            if self._shutdown or not self._transport.connected:
                return
            await self._send(request_fault_log(entry))
            await asyncio.sleep(REQUEST_INTERVAL)

    async def change_filter_cycles(
        self, change: Callable[[FilterCycles], FilterCycles]
    ) -> None:
        """Apply `change` to the filter cycles the controller has right now.

        Every write carries both cycles, so it has to start from what the
        controller stores, not from what we last saw: a change made meanwhile,
        here or at the panel, would be written back to its old value. `change`
        may run several times and must give the same result each time.

        Raises TimeoutError if the controller never confirmed the change, and
        at once while the spa is silent, so that calls do not queue up behind
        the lock.
        """
        async with self._filter_cycles_lock:
            for _ in range(FILTER_CYCLES_ATTEMPTS):
                if not self.available:
                    raise TimeoutError("the spa is not answering")
                current = await self._read_filter_cycles()
                if current is None:
                    continue
                wanted = change(current)
                if _filter_cycles_confirmed(wanted, current):
                    return
                self._filter_cycles_written_at = time.monotonic()
                await self._send(set_filter_cycles(wanted))
            current = await self._read_filter_cycles()
            if current is None or not _filter_cycles_confirmed(change(current), current):
                raise TimeoutError("filter cycle change not confirmed")

    async def _read_filter_cycles(self) -> FilterCycles | None:
        """Ask for the filter cycles; None if no answer came.

        Not right after a write, not even one of a call cancelled since: some
        adapters return what they send, and a write looks like an answer.
        """
        since_write = time.monotonic() - self._filter_cycles_written_at
        await asyncio.sleep(max(0.0, REQUEST_INTERVAL - since_write))
        self._filter_cycles_event.clear()
        await self._send(request_control_configuration(3))
        try:
            await asyncio.wait_for(
                self._filter_cycles_event.wait(), FILTER_CYCLES_CONFIRM_TIMEOUT
            )
        except TimeoutError:
            return None
        return self._state.filter_cycles

    async def toggle_item(self, item: ToggleItem) -> None:
        await self._send(toggle(item))

    async def _await_status_since(self, since: float) -> None:
        while self._last_status_at <= since:
            self._status_event.clear()
            await self._status_event.wait()

    async def _await_status_where(self, condition: Callable[[], bool]) -> None:
        while not condition():
            self._status_event.clear()
            await self._status_event.wait()

    def _status_caught_up(self, statuses: int, sent_at: float) -> bool:
        """Whether a command sent back then would show in the status by now."""
        return (
            self._status_count - statuses >= TOGGLE_LOST_AFTER_STATUSES
            and time.monotonic() - sent_at >= TOGGLE_LOST_AFTER_SECONDS
        )

    async def set_pump(self, index: int, speed: int) -> None:
        """Drive pump `index` to `speed` (0 = off).

        The protocol only offers a toggle that advances one step, so this issues
        as many toggles as needed and watches the reported state in between.
        """
        if not 0 <= index < MAX_PUMPS:
            raise ValueError(f"pump index out of range: {index}")
        speeds = self._state.pump_speeds(index)
        if speeds == 0:
            raise ValueError(f"pump {index + 1} is not fitted")

        item = ToggleItem.pump(index)
        if await self._toggle_until(
            item,
            lambda: self._pump_reached(index, speed, speeds),
            lambda: self._state.pump_state(index),
        ):
            return
        _LOGGER.debug(
            "%s: pump %d did not reach %s after %d toggles",
            self.description,
            index + 1,
            speed,
            TOGGLE_LIMIT,
        )

    def _pump_reached(self, index: int, wanted: int, speeds: int) -> bool:
        current = self._state.pump_state(index)
        if speeds == 1:
            # A single-speed pump reports 2 when running, so compare on/off only.
            return (current != 0) == (wanted != 0)
        return current == wanted

    async def set_light(self, index: int, on: bool) -> None:
        await self._set_on_off(
            ToggleItem.light(index), on, lambda: self._state.is_light_on(index)
        )

    async def set_aux(self, index: int, on: bool) -> None:
        await self._set_on_off(
            ToggleItem.aux(index), on, lambda: self._state.is_aux_on(index)
        )

    async def set_mister(self, on: bool) -> None:
        await self._set_on_off(
            ToggleItem.MISTER,
            on,
            lambda: bool(self._state.status and self._state.status.mister),
        )

    async def set_hold(self, on: bool) -> None:
        """Start or end HOLD, the mode that stops the pumps for maintenance.

        The controller also ends it on its own after a while. Raises
        ValueError when the current status does not allow switching: HOLD is a
        toggle, so sending it without knowing the state could do the opposite.
        """

        def is_on() -> bool:
            # Asked again before every toggle: the spa may have restarted since.
            status = self._state.status
            if status is None or not status.hold_switchable:
                raise ValueError("HOLD cannot be switched right now")
            return status.hold

        if not self.available:
            raise ValueError("HOLD cannot be switched right now")
        is_on()
        await self._set_on_off(ToggleItem.HOLD, on, is_on)

    async def _set_on_off(
        self, item: ToggleItem, on: bool, is_on: Callable[[], bool]
    ) -> None:
        """Switch an on/off item, confirming the toggle landed.

        Used to send a single toggle and hope: a toggle lost to a bus
        collision left the light off with nothing to retry it, and the entity
        flipping back to the old state while the status lagged invited a
        second press -- whose toggle, sent against a status that still showed
        the old state, cancelled the first. Reported as a light that needs
        several attempts and does not show the right state.

        For an on/off item a resend is only safe once the first toggle is
        known to be lost: resending one that landed but is reported late
        switches the item straight back. `_toggle_until` sees to that.
        """
        if not await self._toggle_until(item, lambda: is_on() == on, is_on, pending=on):
            _LOGGER.warning(
                "%s: %s did not switch %s",
                self.description,
                item.name.lower(),
                "on" if on else "off",
            )

    async def clear_notification(self) -> None:
        """Acknowledge the reminder showing right now, like on the panel.

        This tells the controller the maintenance was done: it restarts the
        reminder's interval. With no reminder standing nothing is sent.

        Clears exactly one reminder. The controller may show the next one as
        soon as the first is gone, and one toggle too many would acknowledge
        maintenance nobody has read about. So:

        - the reminder is confirmed by a new status before anything is sent;
          the last one may be from before a silence or a lost connection
        - success is "no longer this reminder", not "no reminder"
        - a toggle is resent only once it is known to be lost, and that is
          remembered across calls: a second press knows about the first one's
          toggle even if that call gave up or was cancelled
        - a press right after a reminder was cleared is taken for the second
          half of a double press and ignored

        Raises ValueError for a message this library cannot name: it might be
        a fault rather than maintenance, which belongs in front of someone
        standing at the panel. Raises TimeoutError if the controller did not
        confirm.
        """
        reminder = self._notification
        if reminder is Notification.NONE:
            return
        if reminder is Notification.OTHER:
            raise ValueError("cannot clear a message with an unknown code")
        if time.monotonic() - self._reminder_cleared_at < DOUBLE_PRESS_WINDOW:
            _LOGGER.debug("%s: ignoring a double press", self.description)
            return

        def settled() -> bool:
            return self._notification is not reminder or self._clear_toggle_lost()

        async with self._clear_lock:
            await asyncio.wait_for(
                self._await_status_since(time.monotonic()), TOGGLE_CONFIRM_TIMEOUT
            )
            deadline = time.monotonic() + TOGGLE_LIMIT * TOGGLE_CONFIRM_TIMEOUT
            while self._notification is reminder:
                if self._clear_sent is None or self._clear_toggle_lost():
                    self._clear_sent = (self._status_count, time.monotonic())
                    await self._send(toggle(ToggleItem.CLEAR_NOTIFICATION))
                await asyncio.wait_for(
                    self._await_status_where(settled), deadline - time.monotonic()
                )

    def _clear_toggle_lost(self) -> bool:
        """Whether the last clear toggle demonstrably did not land."""
        return self._clear_sent is not None and self._status_caught_up(*self._clear_sent)

    @property
    def _notification(self) -> Notification:
        status = self._state.status
        return status.notification if status else Notification.NONE

    async def set_blower(self, speed: int) -> None:
        """Drive the blower to `speed`, toggling as needed."""
        speeds = self._state.blower_speeds
        if speeds == 0:
            raise ValueError("this spa has no blower")

        def current() -> int:
            return self._state.status.blower if self._state.status else 0

        await self._toggle_until(
            ToggleItem.BLOWER,
            lambda: (
                (current() != 0) == (speed != 0) if speeds == 1 else current() == speed
            ),
            current,
        )

    async def set_heat_mode(self, mode: HeatMode) -> None:
        """Cycle the heating mode until it matches.

        READY_IN_REST is a transient state the controller enters on its own; it
        cannot be selected, so asking for it is rejected rather than looped on.
        """
        if mode is HeatMode.READY_IN_REST:
            raise ValueError("READY_IN_REST cannot be set, only observed")

        def current() -> HeatMode | None:
            return self._state.status.heat_mode if self._state.status else None

        await self._toggle_until(
            ToggleItem.HEATING_MODE, lambda: current() is mode, current
        )

    async def set_temperature_range(self, temperature_range: TemperatureRange) -> None:
        def current() -> TemperatureRange | None:
            return self._state.status.temperature_range if self._state.status else None

        await self._toggle_until(
            ToggleItem.TEMPERATURE_RANGE, lambda: current() is temperature_range, current
        )

    async def _toggle_until(
        self,
        item: ToggleItem,
        reached: Callable[[], bool],
        observed: Callable[[], object],
        *,
        pending: bool | None = None,
    ) -> bool:
        """Toggle `item` until `reached`; False if it never got there.

        The next toggle goes out only once the previous one was seen to land
        or is known to be lost. That is remembered on the client, not in the
        call: an automation can cancel a call right after its toggle went out,
        and the next one must not judge a status that does not show it yet.

        Calls for the same item run one after another, and only the newest
        still running matters: an older one stops at its next check and
        returns True, since there is nothing left for it to report. If the
        newer one is cancelled before that, the older one carries on.

        `pending` is what `pending_on` reports meanwhile.
        """
        call = _ToggleCall(pending)
        calls = self._toggle_calls.setdefault(item, [])
        calls.append(call)
        if pending is not None:
            self._notify()
        try:
            async with self._toggle_locks.setdefault(item, asyncio.Lock()):
                return await self._step_toggles(
                    item, reached, observed, lambda: calls[-1] is not call
                )
        finally:
            calls.remove(call)
            if pending is not None:
                self._notify()

    async def _step_toggles(
        self,
        item: ToggleItem,
        reached: Callable[[], bool],
        observed: Callable[[], object],
        superseded: Callable[[], bool],
    ) -> bool:
        def settled() -> bool:
            if not self.available:  # the state we know may be from before a gap
                return False
            if item not in self._toggle_sent:
                return True
            before, statuses, sent_at = self._toggle_sent[item]
            return observed() != before or self._status_caught_up(statuses, sent_at)

        toggles = timeouts = 0
        while timeouts < TOGGLE_LIMIT:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    self._await_status_where(settled), TOGGLE_CONFIRM_TIMEOUT
                )
            if superseded():
                return True
            if not settled():  # the bus fell silent: wait, do not toggle into it
                timeouts += 1
                continue
            self._toggle_sent.pop(item, None)
            if reached():
                return True
            if toggles == TOGGLE_LIMIT:
                return False
            toggles += 1
            self._toggle_sent[item] = (observed(), self._status_count, time.monotonic())
            await self._send(toggle(item))
        return False

    @property
    def temperature_unit(self) -> TemperatureUnit:
        if self._state.status is None:
            return TemperatureUnit.CELSIUS
        return self._state.status.temperature_unit

    @property
    def temperature_step(self) -> float:
        """Smallest change the controller accepts."""
        if self.temperature_unit is TemperatureUnit.CELSIUS:
            return 1 / CELSIUS_DIVISOR
        return 1.0

    # ── Internals ────────────────────────────────────────────────────────────

    def _start_tasks(self) -> None:
        self._reader.reset()
        self._last_frame_at = self._last_status_at = 0.0
        self._link_opened_at = time.monotonic()
        self._last_fault_request = time.monotonic()
        if self._reader_task is None or self._reader_task.done():
            self._reader_task = asyncio.create_task(self._read_loop())
        if self._monitor_task is None or self._monitor_task.done():
            self._monitor_task = asyncio.create_task(self._monitor_loop())
        if self._gap_task is None or self._gap_task.done():
            self._gap_task = asyncio.create_task(self._fill_configuration_gaps())

    def _start_fault_sweep(self) -> None:
        """Read the log in the background, once the handshake is done.

        It is 24 requests: inside the handshake they would add five seconds to
        it, and started alongside it they would interleave with the four that
        matter.
        """
        if self._fault_task is None or self._fault_task.done():
            self._fault_task = asyncio.create_task(self.read_fault_log())

    async def _request_configuration(self) -> None:
        """Ask for everything we need to build entities.

        The configuration request (the one carrying a MAC) is sent too, but an
        RS-485 setup without a Wi-Fi module never answers it -- that is expected
        and must not block the handshake.
        """
        for frame in (
            request_configuration(),
            request_control_configuration(1),
            request_control_configuration(2),
            request_control_configuration(3),
        ):
            try:
                await self._transport.write(frame)
            except ConnectionError as err:
                _LOGGER.debug("configuration request failed: %s", err)
                return
            await asyncio.sleep(REQUEST_INTERVAL)

    async def _fill_configuration_gaps(self) -> None:
        """Re-ask for whatever did not come back.

        We write without arbitration onto a bus the control panel is polling
        dozens of times a second, so a request or its answer can be lost in a
        collision -- observed on real hardware, where the model name went
        missing while the hardware description arrived. Only the pieces still
        absent are requested again.
        """
        for _ in range(CONFIGURATION_RETRIES):
            await asyncio.sleep(CONFIGURATION_RETRY_DELAY)
            if self._shutdown or not self._transport.connected:
                return

            missing: list[int] = []
            if self._state.control_configuration is None:
                missing.append(1)
            if self._state.hardware is None:
                missing.append(2)
            if self._state.filter_cycles is None:
                missing.append(3)
            if not missing:
                return

            _LOGGER.debug("%s: re-requesting configuration %s", self.description, missing)
            for kind in missing:
                await self._send(request_control_configuration(kind))
                await asyncio.sleep(REQUEST_INTERVAL)

    async def _send(self, frame: bytes) -> None:
        """Write a frame straight to the bus.

        No arbitration: the Ready tokens on an RS-485 bus are addressed to the
        control panel's channel, never ours, so waiting for one would mean never
        sending. Measured against real hardware.
        """
        try:
            await self._transport.write(frame)
        except ConnectionError as err:
            _LOGGER.warning("%s: send failed: %s", self.description, err)

    async def _read_loop(self) -> None:
        while not self._shutdown:
            try:
                chunk = await self._transport.read()
            except ConnectionError as err:
                _LOGGER.debug("%s: read error: %s", self.description, err)
                await self._transport.close()
                return
            if not chunk:
                _LOGGER.debug("%s: connection closed by peer", self.description)
                await self._transport.close()
                return

            changed = False
            for frame in self._reader.feed(chunk):
                self._last_frame_at = time.monotonic()
                if self._handle(frame):
                    changed = True
            if changed:
                self._notify()

    def _handle(self, frame: bytes) -> bool:
        """Fold one frame into the state. True if something worth reporting changed."""
        message = parse_frame(frame)

        if isinstance(message, StatusUpdate):
            previous = self._state.status
            now = time.monotonic()
            self._state = self._state.with_status(message)
            self._last_status_at = now
            self._status_count += 1
            self._water.observe(
                message,
                now,
                datetime.now(UTC),
                # Not the manual fallback: its "no" may just be the default.
                has_circulation_pump=(
                    self._state.has_circulation_pump
                    if self._state.hardware_reported
                    else None
                ),
            )
            water_changed = self._refresh_water_temperature(now)
            if (
                self._clear_sent is not None
                and previous is not None
                and previous.notification_code != message.notification_code
            ):
                self._clear_sent = None
                self._reminder_cleared_at = self._last_status_at
            self._status_event.set()
            self._check_configured()
            # Ignore the clock ticking so listeners are not woken every minute.
            return (
                previous is None
                or water_changed
                or _significant_change(previous, message)
            )
        if isinstance(message, ControlConfiguration2):
            self._state = self._state.with_hardware(message)
            self._check_configured()
            return True
        if isinstance(message, ControlConfiguration):
            self._state = self._state.with_control_configuration(message)
            return True
        if isinstance(message, FilterCycles):
            self._state = self._state.with_filter_cycles(message)
            self._filter_cycles_event.set()
            return True
        if isinstance(message, FaultLogEntry):
            # The whole log is re-read periodically, so most answers repeat what
            # we already had. Only report when the newest entry actually moves.
            previous_fault = self._state.latest_fault
            self._state = self._state.with_fault(message)
            current_fault = self._state.latest_fault
            return current_fault is not None and (
                previous_fault is None or previous_fault.raw != current_fault.raw
            )
        if isinstance(message, ModuleConfiguration):
            if message.mac_address:
                _LOGGER.debug("%s: MAC %s", self.description, message.mac_address)
                self._state = self._state.with_mac(message.mac_address)
                return True
            return False
        if isinstance(message, UnknownMessage):
            self.unknown_messages += 1
        return False

    def _refresh_water_temperature(self, now: float) -> bool:
        """Re-decide the water temperature shown. True if it changed."""
        water: WaterTemperature | None = self._water.evaluate(self._state.status, now)
        if water == self._state.water_temperature:
            return False
        self._state = self._state.with_water_temperature(water)
        return True

    def _check_configured(self) -> None:
        if not self._configured.is_set() and self._state.ready:
            self._configured.set()

    def _notify(self) -> None:
        for listener in list(self._listeners):
            try:
                listener()
            except Exception:
                _LOGGER.exception("listener raised")

    async def _monitor_loop(self) -> None:
        """Watch the frame clock and rebuild the connection when it stops."""
        backoff = INITIAL_BACKOFF
        was_available = True

        while not self._shutdown:
            try:
                await asyncio.sleep(MONITOR_INTERVAL)
                # `disconnect()` flips the flag from another task while we sleep, so
                # this is reachable even though mypy narrows it out of the loop test.
                if self._shutdown:
                    return  # type: ignore[unreachable]

                now = time.monotonic()
                silent_for = now - max(self._last_frame_at, self._link_opened_at)
                available = self.available
                # The water temperature's time limits run out while the frames
                # stay the same, so nothing in `_handle` would notice them.
                water_changed = self._refresh_water_temperature(now)
                if available != was_available or water_changed:
                    was_available = available
                    self._notify()

                if self._transport.connected and silent_for < RECONNECT_AFTER:
                    # An open link alone proves nothing: a gateway accepts
                    # connections while the spa behind it is off.
                    if self._last_status_at:
                        backoff = INITIAL_BACKOFF
                    now = time.monotonic()
                    if now - self._last_fault_request > FAULT_LOG_INTERVAL:
                        self._last_fault_request = now
                        self._start_fault_sweep()
                    continue

                if self._transport.connected:
                    _LOGGER.info(
                        "%s: no data for %.0fs, reconnecting",
                        self.description,
                        silent_for,
                    )
                    await self._transport.close()

                delay = min(backoff + uniform(0, INITIAL_BACKOFF), MAX_BACKOFF)
                backoff = min(backoff * 2, MAX_BACKOFF)
                await asyncio.sleep(delay)
                if self._shutdown:  # same as above: set concurrently by disconnect()
                    return  # type: ignore[unreachable]

                try:
                    await self._transport.connect()
                except ConnectionError as err:
                    _LOGGER.debug("%s: reconnect failed: %s", self.description, err)
                    continue

                _LOGGER.info("%s: reconnected", self.description)
                self._start_tasks()
                await self._request_configuration()
                self._start_fault_sweep()
            except Exception:
                _LOGGER.exception("%s: connection monitor failed", self.description)
                await asyncio.sleep(MAX_BACKOFF)


def _significant_change(old: StatusUpdate, new: StatusUpdate) -> bool:
    """Whether two status frames differ in anything other than the clock.

    The water temperature is left out: what is shown for it is decided by
    `WaterTemperatureTracker`, so a frame without a reading only wakes the
    listeners when that decision changes.
    """
    return (
        old.pumps != new.pumps
        or old.lights != new.lights
        or old.aux != new.aux
        or old.blower != new.blower
        or old.mister != new.mister
        or old.circulation_pump != new.circulation_pump
        or old.heating != new.heating
        or old.heat_mode != new.heat_mode
        or old.temperature_range != new.temperature_range
        or old.temperature_unit != new.temperature_unit
        or old.target_temperature != new.target_temperature
        or old.filter_cycle_running != new.filter_cycle_running
        or old.notification_code != new.notification_code
        or old.mode != new.mode
        or old.priming != new.priming
        or old.twenty_four_hour_time != new.twenty_four_hour_time
    )


def _one_minute_later(hour: int, minute: int) -> tuple[int, int]:
    """`hour:minute` advanced by one minute, wrapping at 60 and 24.

    `set_clock` confirms against this too: the spa clock has no seconds, so
    its minute can roll over during the write/confirm exchange.
    """
    if minute == 59:
        return (hour + 1) % 24, 0
    return hour, minute + 1


def _filter_cycles_confirmed(written: FilterCycles, received: FilterCycles) -> bool:
    """Whether `received` carries the same cycle values as `written`.

    Never compare `FilterCycles` with `==`: it is a plain dataclass, so that
    also compares the inherited `channel`/`raw` fields -- the literal wire
    bytes of whichever frame each side came from. `written` is normally built
    with `FilterCycles.with_start`/`with_duration` off an *older* confirmed
    frame, so its `raw` is stale by construction even once the controller has
    genuinely applied the new values; `==` would then never confirm a write,
    no matter how many times it is retried. Same reasoning as
    `_significant_change` just above.
    """
    return (
        written.cycle_1_start_hour == received.cycle_1_start_hour
        and written.cycle_1_start_minute == received.cycle_1_start_minute
        and written.cycle_1_duration_hours == received.cycle_1_duration_hours
        and written.cycle_1_duration_minutes == received.cycle_1_duration_minutes
        and written.cycle_2_enabled == received.cycle_2_enabled
        and written.cycle_2_start_hour == received.cycle_2_start_hour
        and written.cycle_2_start_minute == received.cycle_2_start_minute
        and written.cycle_2_duration_hours == received.cycle_2_duration_hours
        and written.cycle_2_duration_minutes == received.cycle_2_duration_minutes
    )
