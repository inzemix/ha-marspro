"""Time platform: when the lamp's schedule switches it on and off."""
from datetime import time

from homeassistant.components.time import TimeEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .climate_config import WRITABLE_TYPES
from .const import DOMAIN
from .lamp_timer import async_set_lamp_timer, lamp_periods

# One write at a time: on and off time are in the same block, and two writes
# starting from the same configuration would undo each other.
PARALLEL_UPDATES = 1

FIELDS = (
    ("startTime", "Light On", "mdi:lightbulb-on-outline"),
    ("endTime", "Light Off", "mdi:lightbulb-off-outline"),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up the lamp schedule times."""
    state = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([
        MarsProLampTime(state, dev, field, label, icon)
        for dev in state["devices"]
        if dev["productType"] in WRITABLE_TYPES
        for field, label, icon in FIELDS
    ])


class MarsProLampTime(TimeEntity):
    """Start or end of the lamp's schedule (used in the light's Timer mode)."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, state: dict, device_info: dict, field: str, label: str, icon: str):
        self._state = state
        self._serial = device_info["serial"]
        self._model = device_info["model"]
        self._field = field
        self._attr_unique_id = f"marspro_{self._serial}_light_timer_{field}"
        self._attr_name = f"{device_info['name']} {label}"
        self._attr_icon = icon
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self._serial)},
            name=device_info["name"],
            model=device_info["productType"],
            manufacturer="Mars Hydro",
        )

    @property
    def native_value(self) -> time | None:
        periods = lamp_periods(self._state, self._serial)
        seconds = periods[0].get(self._field) if periods else None
        if not isinstance(seconds, int) or not 0 <= seconds < 86400:
            return None
        return time(seconds // 3600, seconds % 3600 // 60, seconds % 60)

    @property
    def available(self) -> bool:
        return self.native_value is not None

    async def async_set_value(self, value: time) -> None:
        await async_set_lamp_timer(
            self.hass, self._state, self._serial, self._model, self._field,
            value.hour * 3600 + value.minute * 60 + value.second,
        )
