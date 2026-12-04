"""Async TCP client for the AirTouch 3 protocol.

Protocol parsing is based on bradmatt275/ha-airtouch3 (MIT licence).
Connection handling was reworked so that:
  * every read has an overall deadline (a silent unit can no longer hang it),
  * high-level operations are serialised and spaced out (the unit locks up
    if flooded with commands),
  * on/off toggles are only sent after checking fresh state, and verified after.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
import logging
import time
from typing import Iterable, List, Optional

from . import const
from .models import AcMode, AcState, FanSpeed, SensorState, SystemState, TouchpadState, ZoneState

LOGGER = logging.getLogger(__name__)


GATEWAY_BRAND_MAP: dict[int, int] = {
    0: 0,
    5: 5,
    8: 1,
    13: 2,
    15: 6,
    16: 4,
    18: 14,
    20: 12,
    21: 7,
    31: 10,
    34: 2,
    224: 11,
    225: 13,
    226: 15,
    255: 2,
}


class AirTouch3Error(Exception):
    """Raised when an operation on the unit fails."""


class MessageBuffer:
    """Accumulates TCP stream data into framed messages."""

    def __init__(self) -> None:
        self.buffer = bytearray()

    def clear(self) -> None:
        """Drop any partial data."""
        self.buffer.clear()

    def add_data(self, data: bytes) -> list[bytes]:
        """Add data and return complete 492-byte messages."""
        self.buffer.extend(data)
        messages: list[bytes] = []
        while True:
            if (
                len(self.buffer) >= const.INTERNET_MSG_SIZE
                and self.buffer[100:108] == b"\x00" * 8
            ):
                LOGGER.debug("Dropping internet-mode frame (%s bytes)", const.INTERNET_MSG_SIZE)
                del self.buffer[: const.INTERNET_MSG_SIZE]
                continue

            if len(self.buffer) >= const.STATE_MSG_SIZE:
                messages.append(bytes(self.buffer[: const.STATE_MSG_SIZE]))
                del self.buffer[: const.STATE_MSG_SIZE]
                continue

            break
        return messages


class AirTouch3Client:
    """Async client for AirTouch 3 device communication.

    Public methods take ``_op_lock`` so that a multi-step operation (e.g. stepping
    a setpoint from 20 to 24) is never interleaved with a poll or another command.
    Private ``_``-prefixed methods assume the lock is already held.
    """

    def __init__(self, host: str, port: int = const.DEFAULT_PORT) -> None:
        """Initialize the client."""
        self.host = host
        self.port = port
        self.reader: Optional[asyncio.StreamReader] = None
        self.writer: Optional[asyncio.StreamWriter] = None
        self._buffer = MessageBuffer()
        self._op_lock = asyncio.Lock()
        self._last_send = 0.0
        self._latest_state: Optional[SystemState] = None
        # Wireless sensors transmit intermittently; once seen, remember them.
        self._known_wireless_sensors: set[int] = set()

    # ------------------------------------------------------------------ #
    # Connection
    # ------------------------------------------------------------------ #

    @property
    def connected(self) -> bool:
        """Return True if socket is connected."""
        return self.writer is not None and not self.writer.is_closing()

    @property
    def latest_state(self) -> Optional[SystemState]:
        """Most recent parsed state (may be stale)."""
        return self._latest_state

    async def connect(self) -> bool:
        """Connect and read the initial state. Safe to call when connected."""
        async with self._op_lock:
            try:
                await self._ensure_connected()
            except AirTouch3Error as err:
                LOGGER.error("%s", err)
                return False
            return True

    async def disconnect(self) -> None:
        """Close connection."""
        async with self._op_lock:
            await self._close()

    async def _close(self) -> None:
        writer = self.writer
        self.reader = None
        self.writer = None
        self._buffer.clear()
        if writer:
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), timeout=2)
            except Exception:  # noqa: BLE001
                pass

    async def _ensure_connected(self) -> None:
        if self.connected:
            return
        try:
            self.reader, self.writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port),
                timeout=const.CONNECT_TIMEOUT,
            )
        except (asyncio.TimeoutError, OSError) as err:
            self.reader = None
            self.writer = None
            raise AirTouch3Error(
                f"Cannot connect to AirTouch 3 at {self.host}:{self.port}: {err!r}"
            ) from err
        self._buffer.clear()
        LOGGER.debug("Connected to %s:%s", self.host, self.port)
        await self._request_state()

    # ------------------------------------------------------------------ #
    # Low level I/O (lock held)
    # ------------------------------------------------------------------ #

    async def _drain_stale_data(self) -> None:
        """Discard broadcasts that piled up between requests so the next frame is fresh."""
        if not self.reader:
            return
        while True:
            try:
                data = await asyncio.wait_for(self.reader.read(4096), timeout=0.05)
            except asyncio.TimeoutError:
                break
            except Exception:  # noqa: BLE001
                break
            if not data:
                break
        self._buffer.clear()

    async def _write(self, command: bytes) -> None:
        """Send one command, keeping a minimum gap between commands."""
        assert self.writer
        wait = const.COMMAND_GAP - (time.monotonic() - self._last_send)
        if wait > 0:
            await asyncio.sleep(wait)
        await self._drain_stale_data()
        try:
            self.writer.write(command)
            await self.writer.drain()
        except Exception as err:  # noqa: BLE001
            await self._close()
            raise AirTouch3Error(f"Failed to send command: {err!r}") from err
        finally:
            self._last_send = time.monotonic()

    async def _wait_for_state(self) -> SystemState:
        """Read until one full state frame is parsed, or give up after STATE_TIMEOUT."""
        assert self.reader
        deadline = time.monotonic() + const.STATE_TIMEOUT
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                await self._close()
                raise AirTouch3Error("Timed out waiting for state from AirTouch 3")
            try:
                data = await asyncio.wait_for(
                    self.reader.read(1024), timeout=min(const.READ_TIMEOUT, remaining)
                )
            except asyncio.TimeoutError:
                continue
            except Exception as err:  # noqa: BLE001
                await self._close()
                raise AirTouch3Error(f"Socket read failed: {err!r}") from err

            if not data:
                await self._close()
                raise AirTouch3Error("Connection closed by AirTouch 3")

            for msg in self._buffer.add_data(data):
                try:
                    state = self._parse_state(msg)
                except Exception as err:  # noqa: BLE001
                    # Misaligned or corrupt frame: resync on the next request.
                    LOGGER.debug("Discarding unparseable frame: %r", err)
                    self._buffer.clear()
                    continue
                if not self._looks_valid(state):
                    LOGGER.debug("Discarding implausible frame")
                    self._buffer.clear()
                    continue
                self._latest_state = state
                return state

    @staticmethod
    def _looks_valid(state: SystemState) -> bool:
        return 0 < state.zone_count <= const.STATE_ZONE_MAX

    async def _send(self, command: bytes) -> SystemState:
        """Send a command and return the state frame the unit replies with."""
        await self._ensure_connected()
        await self._write(command)
        return await self._wait_for_state()

    async def _request_state(self) -> SystemState:
        """Ask for a fresh state frame."""
        assert self.connected
        await self._write(self._create_command(const.CMD_INIT))
        return await self._wait_for_state()

    async def _fresh_state(self, delay: float = 0.0) -> SystemState:
        if delay:
            await asyncio.sleep(delay)
        await self._ensure_connected()
        return await self._request_state()

    # ------------------------------------------------------------------ #
    # Public API
    # ------------------------------------------------------------------ #

    async def refresh_state(self) -> SystemState:
        """Poll the unit for current state."""
        async with self._op_lock:
            await self._ensure_connected()
            return await self._request_state()

    async def get_state(self) -> Optional[SystemState]:
        """Return cached state, fetching if none yet (used by config flow)."""
        if self._latest_state:
            return self._latest_state
        try:
            return await self.refresh_state()
        except AirTouch3Error as err:
            LOGGER.error("%s", err)
            return None

    async def set_ac_power(self, ac_num: int, on: bool) -> SystemState:
        """Turn an AC on or off. Only toggles if fresh state says it's needed."""
        async with self._op_lock:
            state = await self._fresh_state()
            if state.ac_units[ac_num].power_on == on:
                return state
            await self._send(self._create_command(const.CMD_AC, ac_num, const.AC_POWER_TOGGLE, 0))
            state = await self._fresh_state(const.VERIFY_DELAY)
            if state.ac_units[ac_num].power_on != on:
                LOGGER.warning(
                    "AC %s power did not change to %s (unit may be slow); not retrying",
                    ac_num + 1, "on" if on else "off",
                )
            return state

    async def set_ac_mode(self, ac_num: int, mode: AcMode) -> SystemState:
        """Set AC mode."""
        async with self._op_lock:
            state = await self._fresh_state()
            if state.ac_units[ac_num].mode == mode:
                return state
            value = self._encode_mode(mode, state.ac_units[ac_num].brand_id)
            await self._send(self._create_command(const.CMD_AC, ac_num, const.AC_MODE, value))
            return await self._fresh_state(const.VERIFY_DELAY)

    async def set_ac_fan_speed(self, ac_num: int, speed: FanSpeed) -> SystemState:
        """Set AC fan speed."""
        async with self._op_lock:
            state = await self._fresh_state()
            if state.ac_units[ac_num].fan_speed == speed:
                return state
            value = self._encode_fan_speed(
                speed, state.ac_units[ac_num].brand_id, self._get_supported_fan_bitmap(ac_num)
            )
            await self._send(self._create_command(const.CMD_AC, ac_num, const.AC_FAN, value))
            return await self._fresh_state(const.VERIFY_DELAY)

    async def set_ac_setpoint(self, ac_num: int, target: int) -> SystemState:
        """Step the AC setpoint to target (the unit only accepts +/-1 commands)."""
        target = max(const.MIN_TEMP, min(const.MAX_TEMP, int(target)))
        async with self._op_lock:
            return await self._step_to(
                target,
                read=lambda s: s.ac_units[ac_num].setpoint,
                up=self._create_command(const.CMD_AC, ac_num, const.AC_TEMP_UP, 0),
                down=self._create_command(const.CMD_AC, ac_num, const.AC_TEMP_DOWN, 0),
                label=f"AC {ac_num + 1} setpoint",
            )

    async def set_zone_power(self, zone: int, on: bool) -> SystemState:
        """Turn a zone on or off. Only toggles if fresh state says it's needed."""
        async with self._op_lock:
            state = await self._fresh_state()
            self._check_zone(state, zone)
            if state.zones[zone].is_on == on:
                return state
            await self._send(self._create_command(const.CMD_ZONE, zone, const.ZONE_TOGGLE, 0))
            state = await self._fresh_state(const.VERIFY_DELAY)
            if state.zones[zone].is_on != on:
                LOGGER.warning(
                    "Zone %s did not turn %s; not retrying", zone + 1, "on" if on else "off"
                )
            return state

    async def set_zone_temperature_control(self, zone: int, enabled: bool) -> SystemState:
        """Switch a zone between temperature control and damper % control."""
        async with self._op_lock:
            return await self._set_zone_control(zone, enabled)

    async def set_zone_setpoint(self, zone: int, target: int) -> SystemState:
        """Set a zone's target temperature, switching it to temperature control if needed."""
        target = max(const.MIN_TEMP, min(const.MAX_TEMP, int(target)))
        async with self._op_lock:
            state = await self._set_zone_control(zone, True)
            if not state.zones[zone].temperature_control:
                raise AirTouch3Error(f"Zone {zone + 1} would not switch to temperature control")
            return await self._step_to(
                target,
                read=lambda s: s.zones[zone].setpoint,
                up=self._create_command(const.CMD_ZONE, zone, const.ZONE_DAMPER_UP, const.ZONE_VALUE_ADJUST),
                down=self._create_command(const.CMD_ZONE, zone, const.ZONE_DAMPER_DOWN, const.ZONE_VALUE_ADJUST),
                label=f"Zone {zone + 1} setpoint",
            )

    async def set_zone_damper(self, zone: int, target_percent: int) -> SystemState:
        """Set a zone's damper %, switching it to percentage control if needed."""
        target = max(0, min(100, int(round(target_percent / 5) * 5)))
        async with self._op_lock:
            state = await self._set_zone_control(zone, False)
            if state.zones[zone].temperature_control:
                raise AirTouch3Error(f"Zone {zone + 1} would not switch to damper control")
            return await self._step_to(
                target,
                read=lambda s: s.zones[zone].damper_percent,
                up=self._create_command(const.CMD_ZONE, zone, const.ZONE_DAMPER_UP, const.ZONE_VALUE_ADJUST),
                down=self._create_command(const.CMD_ZONE, zone, const.ZONE_DAMPER_DOWN, const.ZONE_VALUE_ADJUST),
                label=f"Zone {zone + 1} damper",
            )

    async def sync_time(self, timestamp: datetime | None = None) -> None:
        """Send the current time to the unit (no reply expected)."""
        async with self._op_lock:
            await self._ensure_connected()
            await self._write(self._create_time_sync_command(timestamp or datetime.now()))

    # ------------------------------------------------------------------ #
    # Helpers (lock held)
    # ------------------------------------------------------------------ #

    @staticmethod
    def _check_zone(state: SystemState, zone: int) -> None:
        if not 0 <= zone < len(state.zones):
            raise AirTouch3Error(f"Zone {zone + 1} does not exist")

    async def _set_zone_control(self, zone: int, temperature: bool) -> SystemState:
        state = await self._fresh_state()
        self._check_zone(state, zone)
        z = state.zones[zone]
        if temperature and not z.has_sensor:
            raise AirTouch3Error(f"Zone {zone + 1} has no temperature sensor")
        if z.temperature_control == temperature:
            return state
        await self._send(
            self._create_command(const.CMD_ZONE, zone, const.ZONE_TOGGLE, const.ZONE_MODE_TOGGLE)
        )
        return await self._fresh_state(const.VERIFY_DELAY)

    async def _step_to(self, target, read, up: bytes, down: bytes, label: str) -> SystemState:
        """Send up/down steps until read(state) == target.

        Re-reads fresh state after every step, and stops if a step has no effect
        twice in a row (so a stuck value can never cause runaway commands).
        """
        state = await self._fresh_state()
        stalls = 0
        for _ in range(const.MAX_STEPS):
            current = read(state)
            if current is None:
                raise AirTouch3Error(f"{label} is not available")
            if current == target:
                return state
            await self._send(up if current < target else down)
            state = await self._fresh_state(0.3)
            if read(state) == current:
                stalls += 1
                if stalls >= 2:
                    raise AirTouch3Error(f"{label} stuck at {current}, wanted {target}")
            else:
                stalls = 0
        raise AirTouch3Error(f"{label} did not reach {target} within {const.MAX_STEPS} steps")

    # ------------------------------------------------------------------ #
    # Message builders and parsing (from bradmatt275/ha-airtouch3)
    # ------------------------------------------------------------------ #

    def _create_command(self, cmd: int, p1: int = 0, p2: int = 0, p3: int = 0) -> bytes:
        """Create 13-byte command message."""
        message = bytearray(
            [
                const.MSG_HEADER,
                cmd,
                const.MSG_LENGTH,
                p1 & 0xFF,
                p2 & 0xFF,
                p3 & 0xFF,
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,
            ]
        )
        checksum = sum(message) & 0xFF
        message.append(checksum)
        return bytes(message)

    def _create_time_sync_command(self, when: datetime) -> bytes:
        """Build a 0x8B time synchronisation command.

        Protocol format (per documentation):
        - Byte 3: Year (2-digit, e.g., 25 for 2025)
        - Byte 4: Month - 1 (0-11)
        - Byte 5: Day - 1 (0-30)
        - Byte 6: Hour (0-23)
        - Byte 7: Minute - 1 (0-58), protocol quirk: minute 0 maps to 0
        """
        year = when.year % 100
        month = max(0, min(11, when.month - 1))
        day = max(0, min(30, when.day - 1))
        hour = max(0, min(23, when.hour))
        # Protocol expects minute - 1, range 0-58
        # Minute 0 maps to 0 (device interprets as minute 1 or handles specially)
        minute = max(0, min(58, when.minute - 1))

        message = bytearray(
            [
                const.MSG_HEADER,
                const.CMD_TIME_SYNC,
                const.MSG_LENGTH,
                year,
                month,
                day,
                hour,
                minute,
                0x00,
                0x00,
                0x00,
                0x00,
            ]
        )
        checksum = sum(message) & 0xFF
        message.append(checksum)
        return bytes(message)

    def _parse_state(self, data: bytes) -> SystemState:
        """Parse 492-byte state message into a SystemState."""
        # LOGGER.debug("Parsing state message (%d bytes)", len(data))
        device_id = "".join(str(data[i] & 0x0F) for i in range(const.OFFSET_DEVICE_ID, const.OFFSET_DEVICE_ID + 8))
        system_name = bytes(
            data[const.OFFSET_SYSTEM_NAME : const.OFFSET_SYSTEM_NAME + const.STATE_SYSTEM_NAME_LENGTH]
        ).decode("ascii", errors="ignore").replace("\x00", " ").strip()
        zone_count = data[352]
        is_dual_ducted = bool(data[353] & 0x01)

        ac_units: list[AcState] = []
        for ac_num in range(2):
            status = data[const.OFFSET_AC_STATUS + ac_num]
            # App uses bit 7 for power (substring(0,1) on binary string with MSB first)
            # Bit 1 is error flag
            power_on = bool(status & 0x80)
            has_error = bool(status & 0x02)
            # if LOGGER.isEnabledFor(logging.DEBUG):
            #     LOGGER.debug(
            #         "AC %d: status_byte=0x%02x (%s), power_on=%s (bit7), has_error=%s (bit1)",
            #         ac_num + 1, status, format(status, '08b'), power_on, has_error
            #     )

            brand_id = data[const.OFFSET_AC_BRAND + ac_num]
            unit_id = data[const.OFFSET_AC_UNIT_ID + ac_num]
            if brand_id == 0 and unit_id in GATEWAY_BRAND_MAP:
                brand_id = GATEWAY_BRAND_MAP[unit_id]

            mode_raw = data[const.OFFSET_AC_MODE + ac_num] & 0x7F
            mode = self._decode_mode(mode_raw, brand_id)

            fan_byte = data[const.OFFSET_AC_FAN + ac_num]
            supported_bitmap = (fan_byte >> 4) & 0x0F
            fan_speed_value = fan_byte & 0x0F
            fan_speed = self._decode_fan_speed(fan_speed_value, brand_id, supported_bitmap)
            supported_fans = self._decode_supported_fans(supported_bitmap)

            setpoint = data[const.OFFSET_AC_SETPOINT + ac_num] & 0x7F
            room_temp_raw = data[const.OFFSET_AC_ROOM_TEMP + ac_num]
            room_temp = room_temp_raw - 256 if room_temp_raw > 127 else room_temp_raw

            error_low = data[const.OFFSET_AC_ERROR + (ac_num * 2)]
            error_high = data[const.OFFSET_AC_ERROR + (ac_num * 2) + 1]
            error_code = error_low + (error_high << 8)
            if brand_id == const.BRAND_REMAP_11 and 109 <= error_code <= 116:
                error_code = 0

            name_start = const.OFFSET_AC_NAMES + (ac_num * const.STATE_AC_NAME_LENGTH)
            name = bytes(
                data[name_start : name_start + const.STATE_AC_NAME_LENGTH]
            ).decode("ascii", errors="ignore").replace("\x00", " ").strip()

            control_mode = self._derive_control_mode(unit_id, brand_id)

            ac_units.append(
                AcState(
                    ac_number=ac_num,
                    name=name or f"AC {ac_num + 1}",
                    power_on=power_on,
                    mode=mode,
                    fan_speed=fan_speed,
                    setpoint=setpoint,
                    room_temp=room_temp,
                    brand_id=brand_id,
                    has_error=has_error,
                    error_code=error_code,
                    supported_fan_speeds=supported_fans,
                    control_mode=control_mode,
                )
            )

        # Parse touchpad assignments first (needed to determine has_sensor for zones)
        # Touchpad zone assignment: value is 1-indexed zone number, 0 means unassigned
        touchpad1_zone = data[const.OFFSET_TOUCHPAD_ZONE] - 1  # Convert to 0-indexed, -1 if unassigned
        touchpad2_zone = data[const.OFFSET_TOUCHPAD_ZONE + 1] - 1

        zones: list[ZoneState] = []
        for zone_num in range(zone_count):
            name_start = const.OFFSET_ZONE_NAMES + (zone_num * const.STATE_ZONE_NAME_LENGTH)
            name = bytes(
                data[name_start : name_start + const.STATE_ZONE_NAME_LENGTH]
            ).decode("ascii", errors="ignore").replace("\x00", " ").strip()

            group_byte = data[const.OFFSET_GROUP_DATA + zone_num]
            data_index = (group_byte >> 4) & 0x0F
            if not (0 <= data_index < const.STATE_ZONE_MAX):
                data_index = zone_num

            zone_data = data[const.OFFSET_ZONE_DATA + data_index]

            # IMPORTANT: The damper byte (offset 248) is indexed by zone_num, NOT data_index.
            # Both damper percentage (bits 0-6) and temperature control mode (bit 7) use zone_num.
            # This was verified by testing - data_index gives wrong damper values for zones
            # where data_index != zone_num.
            damper_byte = data[const.OFFSET_ZONE_DAMPER + zone_num]
            damper_value = damper_byte & 0x7F
            damper_percent = min(100, damper_value * 5)
            temperature_control = bool(damper_byte & 0x80)

            # Zone data bits (MSB-first as per Android app's toFullBinaryString):
            # - Bit 7 (0x80): Zone ON/OFF state (1=ON, 0=OFF)
            # - Bit 6 (0x40): Spill mode indicator
            # - Bits 5-3: Program number
            # The Android app uses bit 7 for ON/OFF determination (see WifiCommService.java)
            is_on = bool(zone_data & 0x80)
            is_spill = bool(zone_data & 0x40)
            active_program = (zone_data >> 2) & 0x07

            # IMPORTANT: Feedback/setpoint is indexed by zone_num, NOT data_index.
            # This was verified by testing - data_index gives wrong setpoint values
            # for zones where data_index != zone_num.
            feedback = data[const.OFFSET_ZONE_FEEDBACK + zone_num]
            sensor_source = (feedback >> 5) & 0x07
            # Setpoint is bits 0-4 + 1 (stored as value - 1)
            # Testing: 28°C shows as raw 27 in bits 0-4, so we add 1
            setpoint_raw = feedback & 0x1F
            setpoint = (setpoint_raw + 1) if sensor_source > 0 else None

            # Zone has temperature capability if ANY of these are true:
            # 1. Touchpad 1 or 2 is assigned to this zone
            # 2. Wireless sensor slot (zone_num * 2) is available
            # 3. Wireless sensor slot (zone_num * 2 + 1) is available
            # This matches Android app's CalculateGroupTemp logic
            has_touchpad = (touchpad1_zone == zone_num) or (touchpad2_zone == zone_num)
            sensor1_slot = zone_num * 2
            sensor2_slot = zone_num * 2 + 1

            # Check current availability from the raw data
            sensor1_available_now = (
                sensor1_slot < const.STATE_SENSOR_SLOTS
                and bool(data[const.OFFSET_WIRELESS_SENSORS + sensor1_slot] & 0x80)
            )
            sensor2_available_now = (
                sensor2_slot < const.STATE_SENSOR_SLOTS
                and bool(data[const.OFFSET_WIRELESS_SENSORS + sensor2_slot] & 0x80)
            )

            # Sticky detection: once a wireless sensor is seen, remember it.
            # Wireless sensors transmit intermittently to save battery, causing
            # the available bit to flicker. Physical sensors don't disappear,
            # so we treat detection as permanent (until integration reload).
            if sensor1_available_now:
                self._known_wireless_sensors.add(sensor1_slot)
            if sensor2_available_now:
                self._known_wireless_sensors.add(sensor2_slot)

            has_wireless_sensor1 = sensor1_slot in self._known_wireless_sensors
            has_wireless_sensor2 = sensor2_slot in self._known_wireless_sensors
            has_sensor = has_touchpad or has_wireless_sensor1 or has_wireless_sensor2

            # Log when using cached sensor presence for debugging
            used_cache1 = has_wireless_sensor1 and not sensor1_available_now
            used_cache2 = has_wireless_sensor2 and not sensor2_available_now
            if used_cache1 or used_cache2:
                LOGGER.debug(
                    "Zone %d (%s): using cached sensor presence (slot1=%s, slot2=%s)",
                    zone_num, name, used_cache1, used_cache2
                )
            LOGGER.debug(
                "Zone %d (%s): has_touchpad=%s, has_wireless1=%s, has_wireless2=%s, has_sensor=%s",
                zone_num, name, has_touchpad, has_wireless_sensor1, has_wireless_sensor2, has_sensor
            )

            zones.append(
                ZoneState(
                    zone_number=zone_num,
                    data_index=data_index,
                    name=name or f"Zone {zone_num + 1}",
                    is_on=is_on,
                    is_spill=is_spill,
                    damper_percent=damper_percent,
                    active_program=active_program,
                    setpoint=setpoint,
                    sensor_source=sensor_source,
                    temperature_control=temperature_control,
                    has_sensor=has_sensor,
                )
            )
        touchpads: list[TouchpadState] = []
        for tp_index in range(const.STATE_TOUCHPAD_COUNT):
            zone_assign = data[const.OFFSET_TOUCHPAD_ZONE + tp_index]
            assigned_zone = zone_assign - 1 if zone_assign > 0 else -1
            temp_raw = data[const.OFFSET_TOUCHPAD_TEMP + tp_index]
            # Temperature is in bits 0-6 (mask 0x7F)
            temp_value = temp_raw & 0x7F
            touchpads.append(
                TouchpadState(
                    touchpad_number=tp_index + 1,
                    assigned_zone=assigned_zone,
                    temperature=temp_value if temp_value > 0 else None,
                )
            )

        sensors: list[SensorState] = []
        for sensor_index in range(const.STATE_SENSOR_SLOTS):
            raw = data[const.OFFSET_WIRELESS_SENSORS + sensor_index]
            # Bit 7 = available, bit 6 = low battery, bits 0-5 = temperature
            available = bool(raw & 0x80)
            low_battery = bool(raw & 0x40)
            temperature = raw & 0x3F
            sensors.append(
                SensorState(
                    sensor_number=sensor_index + 1,
                    available=available,
                    low_battery=low_battery,
                    temperature=temperature,
                )
            )

        return SystemState(
            raw_data=data,
            device_id=device_id,
            system_name=system_name or "AirTouch 3",
            zone_count=zone_count,
            is_dual_ducted=is_dual_ducted,
            ac_units=ac_units,
            zones=zones,
            sensors=sensors,
            touchpads=touchpads,
        )

    def _encode_mode(self, mode: AcMode, brand: int) -> int:
        """Encode AC mode for a command."""
        value = int(mode)
        if brand == const.BRAND_REMAP_11:
            remap = {0: 0, 1: 2, 2: 3, 3: 4, 4: 1}
            return remap.get(value, value)
        if brand == const.BRAND_REMAP_15:
            remap = {0: 5, 1: 2, 2: 3, 3: 4, 4: 1}
            return remap.get(value, value)
        return value

    def _decode_mode(self, value: int, brand: int) -> AcMode:
        """Decode mode from state, reversing brand remaps."""
        if brand in (const.BRAND_REMAP_11, const.BRAND_REMAP_15):
            decode = {0: 0, 1: 4, 2: 1, 3: 2, 4: 3, 5: 0}
            value = decode.get(value, value)
        try:
            return AcMode(value)
        except ValueError:
            return AcMode.AUTO

    def _decode_supported_fans(self, supported: int) -> List[FanSpeed]:
        """Return list of supported fan speeds."""
        if supported >= 4:
            modes: Iterable[FanSpeed] = (
                FanSpeed.AUTO,
                FanSpeed.QUIET,
                FanSpeed.LOW,
                FanSpeed.MEDIUM,
                FanSpeed.HIGH,
                FanSpeed.POWERFUL,
            )
        elif supported == 3:
            modes = (FanSpeed.AUTO, FanSpeed.LOW, FanSpeed.MEDIUM, FanSpeed.HIGH)
        elif supported == 2:
            modes = (FanSpeed.AUTO, FanSpeed.LOW, FanSpeed.HIGH)
        else:
            modes = (FanSpeed.AUTO, FanSpeed.LOW, FanSpeed.MEDIUM, FanSpeed.HIGH)
        return list(modes)

    def _decode_fan_speed(self, value: int, brand: int, supported: int) -> FanSpeed:
        """Decode fan speed from state value.

        Based on app's ACInfo.formatFanSpeed():
        - 0 = Auto, 1 = Low, 2 = Medium, 3 = High, 4 = Powerful
        - Brand 15: value 4 = Auto
        - Brand 2 with supported=4: use value-1 as index
        """
        if brand == const.BRAND_REMAP_15 and value == 4:
            return FanSpeed.AUTO
        if value == 0 or value >= 5:
            return FanSpeed.AUTO

        if brand == const.BRAND_SPECIAL_FAN and supported >= 4:
            value = max(1, value - 1)

        mapping = {
            1: FanSpeed.LOW,
            2: FanSpeed.MEDIUM,
            3: FanSpeed.HIGH,
            4: FanSpeed.POWERFUL,
        }
        return mapping.get(value, FanSpeed.AUTO)

    def _encode_fan_speed(self, speed: FanSpeed, brand: int, supported: int) -> int:
        """Encode fan speed command value.

        Based on app's ACInfo.formatFanSpeed():
        - Low = 1, Medium = 2, High = 3, Powerful = 4
        - Brand 15: Auto = 4, otherwise Auto = 0
        - Brand 2 with supported=4: add 1 to value
        """
        if speed == FanSpeed.AUTO:
            return 4 if brand == const.BRAND_REMAP_15 else 0

        value_map = {
            FanSpeed.QUIET: 1,  # Treated same as Low for brands without Quiet
            FanSpeed.LOW: 1,
            FanSpeed.MEDIUM: 2,
            FanSpeed.HIGH: 3,
            FanSpeed.POWERFUL: 4,
        }
        value = value_map.get(speed, 0)
        if brand == const.BRAND_SPECIAL_FAN and supported >= 4:
            value += 1
        return value

    def _derive_control_mode(self, unit_id: int, brand_id: int) -> int:
        """Determine control mode level from IDs."""
        if unit_id == 0 and brand_id == 0:
            return 0
        if unit_id == 0:
            return 1
        return 2

    def _get_brand(self, ac_num: int) -> int:
        """Get brand for AC number from latest state."""
        if self._latest_state and len(self._latest_state.ac_units) > ac_num:
            return self._latest_state.ac_units[ac_num].brand_id
        return 0

    def _get_supported_fan_bitmap(self, ac_num: int) -> int:
        """Get supported fan bitmap from latest state fan byte."""
        if not self._latest_state or len(self._latest_state.ac_units) <= ac_num:
            return 0
        # Re-encode to bitmap length from supported list
        supported = self._latest_state.ac_units[ac_num].supported_fan_speeds
        if FanSpeed.POWERFUL in supported:
            return 4
        if FanSpeed.MEDIUM in supported and FanSpeed.HIGH in supported:
            return 3
        if FanSpeed.HIGH in supported:
            return 2
        return 0
