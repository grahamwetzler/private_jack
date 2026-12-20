"""Config flow for Private Jack integration."""

import asyncio
import logging
from typing import Any

import voluptuous as vol

from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult

from .const import (
    DOMAIN,
    CONF_DEVICE_ADDRESS,
    CONF_DEVICE_NAME,
    CONF_DEVICE_SN,
    CONF_DEVICE_TYPE,
    CONF_ENCRYPTION_KEY,
    CONF_MODEL_CODE,
    DEFAULT_SCAN_TIMEOUT,
)
from .lib.ble_client import BleUUIDs, JackeryBleClient, scan_devices

_LOGGER = logging.getLogger(__name__)


class PrivateJackConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Private Jack."""

    VERSION = 1

    def __init__(self) -> None:
        self._discovered_devices: dict[str, dict[str, Any]] = {}
        self._scan_failed = False

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> ConfigFlowResult:
        """Handle a device found by Home Assistant."""
        await self.async_set_unique_id(discovery_info.address)
        self._abort_if_unique_id_configured()
        device = self._read_advertisement(discovery_info)
        if not device:
            return self.async_abort(reason="not_supported")
        self._discovered_devices[discovery_info.address] = device
        self.context["title_placeholders"] = {"name": f"Jackery {device[CONF_DEVICE_NAME]}"}
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask before adding a discovered device."""
        address, info = next(iter(self._discovered_devices.items()))
        if user_input is not None:
            return self.async_create_entry(
                title=info[CONF_DEVICE_NAME],
                data={CONF_DEVICE_ADDRESS: address, **info},
            )
        self._set_confirm_only()
        return self.async_show_form(
            step_id="confirm",
            description_placeholders={"name": info[CONF_DEVICE_NAME], "address": address},
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step - scan for devices."""
        if user_input:  # Empty when retrying a scan that found nothing
            address = user_input["device"]
            device_info = self._discovered_devices[address]

            await self.async_set_unique_id(address, raise_on_progress=False)
            self._abort_if_unique_id_configured()

            return self.async_create_entry(
                title=device_info[CONF_DEVICE_NAME],
                data={
                    CONF_DEVICE_ADDRESS: address,
                    CONF_DEVICE_NAME: device_info[CONF_DEVICE_NAME],
                    CONF_DEVICE_SN: device_info.get(CONF_DEVICE_SN, ""),
                    CONF_DEVICE_TYPE: device_info[CONF_DEVICE_TYPE],
                    CONF_ENCRYPTION_KEY: device_info.get(CONF_ENCRYPTION_KEY),
                    CONF_MODEL_CODE: device_info.get(CONF_MODEL_CODE),
                },
            )

        # Home Assistant may already have seen the device
        self._discovered_devices = self._find_devices()
        if not self._discovered_devices:
            await self._scan()
            self._discovered_devices |= self._find_devices()

        if not self._discovered_devices:
            return self.async_show_form(
                step_id="user",
                data_schema=vol.Schema({}),
                errors={"base": self._reason_not_found()},
            )

        options = {
            address: f"{info[CONF_DEVICE_NAME]} ({address})"
            for address, info in self._discovered_devices.items()
        }
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({vol.Required("device"): vol.In(options)}),
        )

    @staticmethod
    def _read_advertisement(info: BluetoothServiceInfoBleak) -> dict[str, Any] | None:
        """Return a device's details, or None if its data is missing or damaged.

        The name arrives separately from the data. Home Assistant puts the
        address in its place when it is missing.
        """
        key, serial, model_code = JackeryBleClient()._extract_key_from_advertisement(
            info.manufacturer_data, info.service_data
        )
        if not key:
            return None
        return {
            CONF_DEVICE_NAME: info.name if info.name and info.name != info.address else "HT",
            CONF_DEVICE_SN: serial,
            CONF_DEVICE_TYPE: "portable",
            CONF_ENCRYPTION_KEY: key,
            CONF_MODEL_CODE: model_code,
        }

    def _find_devices(self) -> dict[str, dict[str, Any]]:
        """Return devices Home Assistant has seen, recognized by their data."""
        return {
            info.address: device
            for info in bluetooth.async_discovered_service_info(self.hass, connectable=True)
            if (device := self._read_advertisement(info))
        }

    async def _scan(self) -> None:
        """Give adapters and proxies time to find a device."""
        # Scanners in "auto" mode listen passively, missing half of the data,
        # unless asked for an active scan. Older Home Assistant versions lack this.
        request = getattr(bluetooth, "async_request_active_scan", None)
        scans = [scan_devices(timeout=DEFAULT_SCAN_TIMEOUT)]
        if request:
            scans.append(request(self.hass, DEFAULT_SCAN_TIMEOUT))
        results = await asyncio.gather(*scans, return_exceptions=True)
        self._scan_failed = all(isinstance(result, Exception) for result in results)
        for result in results:
            if isinstance(result, Exception):
                _LOGGER.warning("Bluetooth scan failed: %r", result)
        if isinstance(results[0], list):
            for device in results[0]:
                if device.device_type == "box" or device.encryption_key:
                    self._discovered_devices[device.address] = {
                        CONF_DEVICE_NAME: device.name,
                        CONF_DEVICE_SN: device.device_sn,
                        CONF_DEVICE_TYPE: device.device_type,
                        CONF_ENCRYPTION_KEY: device.encryption_key,
                        CONF_MODEL_CODE: device.model_code,
                    }

    def _reason_not_found(self) -> str:
        """Say which part of Bluetooth discovery failed."""
        if not bluetooth.async_scanner_count(self.hass, connectable=True):
            return "no_connectable_adapter"
        seen = [
            info
            for info in bluetooth.async_discovered_service_info(self.hass, connectable=False)
            if info.name == "HT"
            or BleUUIDs.SERVICE_DATA in info.service_data
            or BleUUIDs.SERVICE_DATA in info.service_uuids
        ]
        if not seen:
            return "scan_failed" if self._scan_failed else "no_devices_found"
        for info in seen:
            _LOGGER.warning(
                "Saw a Jackery that can't be set up: source=%s connectable=%s rssi=%s "
                "service data lengths=%s manufacturer data lengths=%s",
                info.source, info.connectable, info.rssi,
                {k: len(v) for k, v in info.service_data.items()},
                [len(v) for v in info.manufacturer_data.values()],
            )
        if not any(info.connectable for info in seen):
            return "not_connectable"
        return "incomplete_data"
