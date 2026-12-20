"""Buttons: hand the lamp back to its profile, read the profiles again."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import HeliaLuxConfigEntry
from .entity import HeliaLuxEntity

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: HeliaLuxConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(
        [ResumeProfileButton(coordinator, "resume_profile"), ReloadProfilesButton(coordinator, "reload_profiles")]
    )


class ResumeProfileButton(HeliaLuxEntity, ButtonEntity):
    """End the manual color (or daytime) simulation; the lamp follows its own profile again."""

    _platform = "button"

    async def async_press(self) -> None:
        await self.coordinator.async_resume_profile()


class ReloadProfilesButton(HeliaLuxEntity, ButtonEntity):
    """Read profile names and the week plan now (otherwise every 10 minutes)."""

    _platform = "button"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    async def async_press(self) -> None:
        await self.coordinator.async_reload_profiles()
