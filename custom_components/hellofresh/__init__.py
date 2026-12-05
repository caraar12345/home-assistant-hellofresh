"""The HelloFresh (UK) integration."""

from __future__ import annotations

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .coordinator import HelloFreshConfigEntry, HelloFreshCoordinator

PLATFORMS: list[Platform] = [Platform.SENSOR]


async def async_setup_entry(hass: HomeAssistant, entry: HelloFreshConfigEntry) -> bool:
    """Set up HelloFresh from a config entry."""
    # The coordinator registers its own async_shutdown with the entry, which HA
    # also runs when the first refresh fails, so the HTTP session never leaks.
    coordinator = HelloFreshCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: HelloFreshConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
