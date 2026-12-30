"""Select platform: operating mode of the fans."""
from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .actuators import async_write_and_read_back
from .climate_config import WRITABLE_TYPES, config_file
from .const import ACTUATORS_CB43, DOMAIN, FAN_MODES, MODE_ACTUATORS, MODE_MANUAL

# One write at a time: two quick changes to the same block would otherwise both
# start from the same configuration, and the second would undo the first.
PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up the operating mode selects."""
    state = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([
        MarsProModeSelect(state, dev, actuator, ACTUATORS_CB43[actuator][1])
        for dev in state["devices"]
        if dev["productType"] in WRITABLE_TYPES
        for actuator in MODE_ACTUATORS
    ])


class MarsProModeSelect(SelectEntity):
    """Operating mode of a fan: manual, timer, cycle or environmental.

    In the environmental modes the controller regulates to its own day/night
    targets (`configFile.target`).
    """

    _attr_options = [MODE_MANUAL, *FAN_MODES]
    _attr_icon = "mdi:tune-variant"

    def __init__(self, state: dict, device_info: dict, actuator: str, label: str):
        self._state = state
        self._serial = device_info["serial"]
        self._model = device_info["model"]
        self._actuator = actuator
        self._attr_unique_id = f"marspro_{self._serial}_{actuator}_mode_select"
        self._attr_name = f"{device_info['name']} {label} Mode"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self._serial)},
            name=device_info["name"],
            model=device_info["productType"],
            manufacturer="Mars Hydro",
        )

    def _block(self) -> dict | None:
        block = (config_file(self._state, self._serial).get("device") or {}).get(self._actuator)
        return block if isinstance(block, dict) else None

    @property
    def available(self) -> bool:
        return self._block() is not None

    @property
    def current_option(self) -> str | None:
        block = self._block() or {}
        if "modeType" not in block:
            return MODE_MANUAL
        # A mode we do not know is shown as unknown, not as Manual.
        return next((m for m, v in FAN_MODES.items() if v == block["modeType"]), None)

    async def async_select_option(self, option: str) -> None:
        manual = option == MODE_MANUAL
        await async_write_and_read_back(
            self.hass, self._state, self._serial, self._model, ["device", self._actuator],
            None if manual else {"modeType": FAN_MODES[option]},
            ("modeType",) if manual else (),
        )
