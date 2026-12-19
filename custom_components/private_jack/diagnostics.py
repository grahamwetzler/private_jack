"""Diagnostics for Private Jack."""

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import CONF_DEVICE_ADDRESS, CONF_DEVICE_SN, CONF_ENCRYPTION_KEY, DOMAIN

REDACT = {CONF_DEVICE_ADDRESS, CONF_DEVICE_SN, CONF_ENCRYPTION_KEY, "wname", "wip", "mac"}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return the latest status without identifiers."""
    coordinator = hass.data[DOMAIN][entry.entry_id]
    return {
        "entry": async_redact_data(dict(entry.data), REDACT),
        "status": async_redact_data(coordinator.data or {}, REDACT),
        "missed_polls": coordinator.misses,
        "last_update_success": coordinator.last_update_success,
    }
