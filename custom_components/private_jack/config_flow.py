"""Config flow for Private Jack integration."""

import logging
from typing import Any

import voluptuous as vol

from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.core import HomeAssistant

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
from .lib.ble_client import JackeryBleClient, scan_devices

_LOGGER = logging.getLogger(__name__)


class PrivateJackConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Private Jack."""

    VERSION = 1

    def __init__(self) -> None:
        self._discovered_devices: dict[str, dict[str, Any]] = {}

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> ConfigFlowResult:
        """Handle a device found by Home Assistant."""
        await self.async_set_unique_id(discovery_info.address)
        self._abort_if_unique_id_configured()
        key, serial, model_code = JackeryBleClient()._extract_key_from_advertisement(
            discovery_info.manufacturer_data, discovery_info.service_data
        )
        if not key:
            return self.async_abort(reason="not_supported")
        self._discovered_devices[discovery_info.address] = {
            CONF_DEVICE_NAME: discovery_info.name,
            CONF_DEVICE_SN: serial,
            CONF_DEVICE_TYPE: "portable",
            CONF_ENCRYPTION_KEY: key,
            CONF_MODEL_CODE: model_code,
        }
        self.context["title_placeholders"] = {"name": f"Jackery {discovery_info.name}"}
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
        errors: dict[str, str] = {}

        if user_input is not None:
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

        # Scan for devices
        try:
            devices = await scan_devices(timeout=DEFAULT_SCAN_TIMEOUT)
        except Exception as e:
            _LOGGER.error("BLE scan failed: %s", e)
            errors["base"] = "scan_failed"
            devices = []

        if not devices and not errors:
            errors["base"] = "no_devices_found"

        self._discovered_devices = {}
        device_options = {}

        for device in devices:
            if device.device_type != "box" and not device.encryption_key:
                _LOGGER.debug("Skipping %s: no usable advertisement", device.address)
                continue
            self._discovered_devices[device.address] = {
                CONF_DEVICE_NAME: device.name,
                CONF_DEVICE_SN: device.device_sn,
                CONF_DEVICE_TYPE: device.device_type,
                CONF_ENCRYPTION_KEY: device.encryption_key,
                CONF_MODEL_CODE: device.model_code,
            }
            label = f"{device.name} ({device.address})"
            if device.device_sn:
                label += f" - SN:{device.device_sn}"
            device_options[device.address] = label

        if not device_options:
            errors.setdefault("base", "no_devices_found")
            return self.async_show_form(
                step_id="user",
                data_schema=vol.Schema({}),
                errors=errors,
            )

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {vol.Required("device"): vol.In(device_options)}
            ),
            errors=errors,
        )
