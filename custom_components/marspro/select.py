"""Select platform: swing angle of the oscillating fan."""
from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .actuators import async_write_and_read_back
from .climate_config import WRITABLE_TYPES, config_file
from .const import DOMAIN, FAN_ANGLE_OFF, FAN_ANGLE_TO_SHAKE

# One write at a time: two quick changes to the same block would otherwise both
# start from the same configuration, and the second would undo the first.
PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up the swing angle selects."""
    state = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([
        MarsProFanAngleSelect(state, dev)
        for dev in state["devices"]
        if dev["productType"] in WRITABLE_TYPES
    ])


class MarsProFanAngleSelect(SelectEntity):
    """Swing angle of the oscillating fan: Off / 45° / 90°."""

    _attr_options = [FAN_ANGLE_OFF, *FAN_ANGLE_TO_SHAKE]
    _attr_icon = "mdi:rotate-3d-variant"

    def __init__(self, state: dict, device_info: dict):
        self._state = state
        self._serial = device_info["serial"]
        self._model = device_info["model"]
        self._attr_unique_id = f"marspro_{self._serial}_fan_oscillation_select"
        self._attr_name = f"{device_info['name']} Oscillation Angle"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self._serial)},
            name=device_info["name"],
            model=device_info["productType"],
            manufacturer="Mars Hydro",
        )

    def _block(self) -> dict | None:
        block = (config_file(self._state, self._serial).get("device") or {}).get("fan")
        return block if isinstance(block, dict) else None

    @property
    def available(self) -> bool:
        return self._block() is not None

    @property
    def current_option(self) -> str | None:
        shake = (self._block() or {}).get("shakeLevel")
        if not shake:
            return FAN_ANGLE_OFF
        # An angle we do not know is shown as unknown, not as "Off".
        return next((a for a, v in FAN_ANGLE_TO_SHAKE.items() if v == shake), None)

    async def async_select_option(self, option: str) -> None:
        off = option == FAN_ANGLE_OFF
        await async_write_and_read_back(
            self.hass, self._state, self._serial, self._model, ["device", "fan"],
            None if off else {"shakeLevel": FAN_ANGLE_TO_SHAKE[option]},
            ("shakeLevel",) if off else (),
        )
