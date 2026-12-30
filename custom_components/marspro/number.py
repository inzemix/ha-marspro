"""Number platform: climate targets and alarm bands (read/write)."""
import asyncio
import logging

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .actuators import async_set_config_field
from .climate_config import CONFIG_VERIFY_DELAY, TARGET_NUMBERS, WRITABLE_TYPES, config_value
from .const import DEVICE_CB43, DEVICE_IHUB10, DOMAIN
from .lamp_timer import async_set_lamp_timer, lamp_periods

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up the climate target / alarm band numbers."""
    state = hass.data[DOMAIN][entry.entry_id]
    entities = [
        MarsProConfigNumber(state, dev, key, spec)
        for dev in state["devices"]
        if dev["productType"] in (DEVICE_IHUB10, DEVICE_CB43)
        for key, spec in TARGET_NUMBERS.items()
    ]
    entities += [
        MarsProLampTimerBrightness(state, dev)
        for dev in state["devices"]
        if dev["productType"] in WRITABLE_TYPES
    ]
    async_add_entities(entities)


class MarsProConfigNumber(NumberEntity):
    """One field of ``configFile.target`` or ``configFile.alarm``."""

    _attr_mode = NumberMode.BOX

    def __init__(self, state: dict, device_info: dict, key: tuple, spec: tuple):
        name, unit, vmin, vmax, step = spec
        self._state = state
        self._serial = device_info["serial"]
        self._model = device_info["model"]
        self._writable = device_info["productType"] in WRITABLE_TYPES
        self._section, self._block, self._field = key
        self._attr_unique_id = f"marspro_{self._serial}_{self._section}_{self._block}_{self._field}"
        self._attr_name = f"{device_info['name']} {name}"
        self._attr_native_unit_of_measurement = unit
        self._attr_native_min_value = vmin
        self._attr_native_max_value = vmax
        self._attr_native_step = step
        # Alarm bands are settings. Targets stay visible as controls, but only
        # where writing them has been validated; elsewhere they are
        # diagnostics, so they do not show up as dashboard controls.
        if self._section == "alarm" and self._writable:
            self._attr_entity_category = EntityCategory.CONFIG
        elif not self._writable:
            self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self._serial)},
            name=device_info["name"],
            model=device_info["productType"],
            manufacturer="Mars Hydro",
        )

    @property
    def native_value(self):
        return config_value(self._state, self._serial, self._section, self._block, self._field)

    @property
    def native_min_value(self) -> float:
        # Never clamp a value the device itself reports.
        value = self.native_value
        vmin = self._attr_native_min_value
        return min(vmin, value) if isinstance(value, (int, float)) else vmin

    @property
    def native_max_value(self) -> float:
        value = self.native_value
        vmax = self._attr_native_max_value
        return max(vmax, value) if isinstance(value, (int, float)) else vmax

    @property
    def available(self):
        return self.native_value is not None

    async def async_set_native_value(self, value: float) -> None:
        if not self._writable:
            raise HomeAssistantError(
                f"Writing {self._section}.{self._block}.{self._field} is only "
                f"validated on {', '.join(WRITABLE_TYPES)} so far (read-only here)."
            )
        # Whole numbers stay integers on the wire, as the vendor app sends them.
        if float(self._attr_native_step).is_integer():
            value = int(round(value))
        else:
            value = round(value, 2)
        sent = await async_set_config_field(
            self.hass, self._state, self._serial, self._model,
            [self._section, self._block], {self._field: value}, strict=True,
        )
        if not sent:
            raise HomeAssistantError(
                f"{self._serial} did not answer the configuration read; "
                f"{self._section}.{self._block}.{self._field} was not changed."
            )
        # Read the configuration back: it updates every target/alarm entity
        # and tells whether the device really took the value.
        await asyncio.sleep(CONFIG_VERIFY_DELAY)
        mqtt = self._state.get("mqtt")
        if mqtt is not None:
            await mqtt.request(self._serial, self._model, "getConfigFile",
                               {"pid": self._serial}, timeout=6.0)
        applied = self.native_value
        if applied != value:
            _LOGGER.warning(
                "Mars Pro: %s did not apply %s.%s.%s=%s (device reports %s)",
                self._serial, self._section, self._block, self._field, value, applied,
            )
        self.async_write_ha_state()


class MarsProLampTimerBrightness(NumberEntity):
    """Brightness of the lamp's schedule.

    This is what the lamp runs at in Timer mode; the light entity sets the
    manual level (`mLevel`) instead.
    """

    _attr_mode = NumberMode.SLIDER
    _attr_icon = "mdi:brightness-6"
    _attr_native_min_value = 0
    _attr_native_max_value = 100
    _attr_native_step = 1
    _attr_native_unit_of_measurement = "%"

    def __init__(self, state: dict, device_info: dict):
        self._state = state
        self._serial = device_info["serial"]
        self._model = device_info["model"]
        self._attr_unique_id = f"marspro_{self._serial}_light_timer_brightness"
        self._attr_name = f"{device_info['name']} Light Timer Brightness"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self._serial)},
            name=device_info["name"],
            model=device_info["productType"],
            manufacturer="Mars Hydro",
        )

    @property
    def native_value(self) -> int | None:
        periods = lamp_periods(self._state, self._serial)
        return periods[0].get("brightness") if periods else None

    @property
    def available(self) -> bool:
        return self.native_value is not None

    async def async_set_native_value(self, value: float) -> None:
        await async_set_lamp_timer(
            self.hass, self._state, self._serial, self._model, "brightness", round(value),
        )
