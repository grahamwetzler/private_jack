"""DataUpdateCoordinator for Private Jack."""

import asyncio
import logging
import time
from datetime import timedelta
from typing import Any, Optional

from bleak import BleakClient
from bleak.exc import BleakError
from bleak_retry_connector import establish_connection

from homeassistant.components.bluetooth import (
    async_ble_device_from_address,
    async_last_service_info,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    DOMAIN,
    CONF_DEVICE_ADDRESS,
    CONF_DEVICE_NAME,
    CONF_DEVICE_TYPE,
    CONF_ENCRYPTION_KEY,
    CONF_MODEL_CODE,
    DEFAULT_UPDATE_INTERVAL,
    SINGLE_REPLY_MODELS,
)
from .lib.ble_client import JackeryBleClient
from .lib.commands import CommandBuilder

_LOGGER = logging.getLogger(__name__)

CONNECT_TIMEOUT = 60
REPLY_TIMEOUT = 25
RESEND_EVERY = 4
COLLECT_TIME = 2
ECHO_TIMEOUT = 5
DISCONNECT_TIMEOUT = 10
CONFIRM_READS = 3
CONFIRM_DELAY = 0.5
MISSES_BEFORE_UNAVAILABLE = 3

# UpdateFailed is a HomeAssistantError; RuntimeError comes from JackeryBleClient.
ERRORS = (BleakError, EOFError, OSError, RuntimeError, TimeoutError, UpdateFailed)


class JackeryBleCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinator that manages BLE connection and polling for a Jackery device."""

    def __init__(self, hass: HomeAssistant, config_data: dict) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"Jackery {config_data.get(CONF_DEVICE_NAME, 'Unknown')}",
            update_interval=timedelta(seconds=DEFAULT_UPDATE_INTERVAL),
        )
        self._address: str = config_data[CONF_DEVICE_ADDRESS]
        self._device_name: str = config_data.get(CONF_DEVICE_NAME, "Jackery")
        self._device_type: str = config_data.get(CONF_DEVICE_TYPE, "portable")
        self._encryption_key: Optional[str] = config_data.get(CONF_ENCRYPTION_KEY)
        self._model_code: Optional[int] = config_data.get(CONF_MODEL_CODE)

        self._client: Optional[JackeryBleClient] = None
        self._command_builder = CommandBuilder(self._device_type)
        self._lock = asyncio.Lock()
        self.misses = 0

    @property
    def device_name(self) -> str:
        return self._device_name

    @property
    def device_address(self) -> str:
        return self._address

    @property
    def device_type(self) -> str:
        return self._device_type

    @property
    def model_code(self) -> Optional[int]:
        return self._model_code

    @property
    def command_builder(self) -> CommandBuilder:
        return self._command_builder

    def _refresh_key(self) -> None:
        """Take the key from the latest advertisement, as a reset can change it."""
        info = async_last_service_info(self.hass, self._address, connectable=True)
        if info is None or self._device_type == "box":
            return
        key, _, model_code = JackeryBleClient()._extract_key_from_advertisement(
            info.manufacturer_data, info.service_data
        )
        if key:
            self._encryption_key = key
            self._model_code = model_code

    async def _connect(self) -> None:
        """Open a new connection."""
        _LOGGER.debug("Connecting to %s (%s)", self._device_name, self._address)
        ble_device = async_ble_device_from_address(self.hass, self._address, connectable=True)
        if not ble_device:
            raise UpdateFailed(
                f"{self._device_name} ({self._address}) is out of Bluetooth range, "
                "its Bluetooth is off, or another app is connected to it"
            )
        self._refresh_key()
        jackery_client = JackeryBleClient(
            encryption_key=self._encryption_key,
            device_type=self._device_type,
            key_is_base64=bool(self._encryption_key),
            model_code=self._model_code,
        )
        client = await establish_connection(BleakClient, ble_device, self._device_name)
        ready = False
        try:
            ready = await jackery_client.connect_with_client(client, self._device_name)
        finally:
            if not ready:
                await client.disconnect()
        if not ready:
            raise UpdateFailed(f"Failed to connect to {self._device_name}")
        self._client = jackery_client

    async def _drop(self) -> None:
        """Close the connection, so the next request starts with a fresh one."""
        client, self._client = self._client, None
        if client:
            try:
                async with asyncio.timeout(DISCONNECT_TIMEOUT):
                    await client.disconnect()
            except TimeoutError:
                _LOGGER.debug("Disconnecting took too long")

    async def _read_status(self) -> dict[str, Any]:
        """Read all properties over the current or a new connection."""
        is_new = not (self._client and self._client.is_connected)
        if is_new:
            await self._drop()
            async with asyncio.timeout(CONNECT_TIMEOUT):
                await self._connect()

        cmd = self._command_builder.query_device_property()
        if self._client.needs_detection:
            responses = await self._client.send_command_collect_all(cmd, collect_time=2.0)
        else:
            single = self._model_code in SINGLE_REPLY_MODELS
            responses = await self._client.request(
                cmd, REPLY_TIMEOUT, RESEND_EVERY, 0 if single else COLLECT_TIME
            )
        data = {
            key: value
            for response in responses
            if "raw_hex" not in response
            for key, value in response.items()
            if not key.startswith("_")
        }
        if not data:
            raise RuntimeError("No response from device")
        _LOGGER.debug("Device data: %s", data)

        if is_new:
            # After the first reply, so this can't get in the way of reading.
            try:
                utc_offset = -time.timezone if time.daylight == 0 else -time.altzone
                await self._client.send_command(
                    self._command_builder.sync_time(utc_offset), wait_response=False
                )
            except RuntimeError as err:
                _LOGGER.debug("Time sync failed: %s", err)
        return data

    async def _read_or_drop(self) -> dict[str, Any]:
        """Read status. Any failure closes the connection.

        A link can stay up while the unit has stopped answering, and would
        otherwise block every later poll.
        """
        done = False
        try:
            data = await self._read_status()
            done = True
            return data
        finally:
            if not done:
                await self._drop()

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data from the device."""
        async with self._lock:
            was_connected = bool(self._client and self._client.is_connected)
            try:
                try:
                    data = await self._read_or_drop()
                except ERRORS as err:
                    if not was_connected:
                        raise
                    _LOGGER.debug("Connection stopped working (%r); reconnecting", err)
                    data = await self._read_or_drop()
            except ERRORS as err:
                self.misses += 1
                reason = str(err) or "no reply from the device"
                if self.data and self.misses < MISSES_BEFORE_UNAVAILABLE:
                    _LOGGER.debug("Missed poll %d: %s", self.misses, reason)
                    return self.data
                raise UpdateFailed(reason) from err
        self.misses = 0
        return data

    async def send_control_command(
        self, command_hex: str, state_key: str, value: int
    ) -> None:
        """Change a setting, and raise unless the device reports the new value."""
        async with self._lock:
            try:
                if not (self._client and self._client.is_connected):
                    await self._read_or_drop()
                try:
                    replies = await self._client.request(command_hex, ECHO_TIMEOUT)
                    _LOGGER.debug("Command reply: %s", replies)
                except TimeoutError:
                    _LOGGER.debug("No reply to the command; checking status")
                for attempt in range(CONFIRM_READS):
                    if attempt:
                        await asyncio.sleep(CONFIRM_DELAY)
                    data = await self._read_or_drop()
                    if data.get(state_key) == value:
                        break
            except ERRORS as err:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="command_failed",
                    translation_placeholders={"error": str(err) or "no reply"},
                ) from err
        self.misses = 0
        self.async_set_updated_data(data)
        if data.get(state_key) != value:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="not_applied"
            )

    async def async_shutdown(self) -> None:
        """Disconnect on shutdown."""
        await super().async_shutdown()
        async with self._lock:
            await self._drop()
