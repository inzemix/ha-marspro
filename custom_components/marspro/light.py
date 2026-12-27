"""Light platform for Mars Pro integration."""
import logging
from homeassistant.components.light import LightEntity, ColorMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.entity import DeviceInfo
from .const import DOMAIN, ACTUATORS_IHUB10, ACTUATORS_CB43, DEVICE_IHUB10, DEVICE_CB43
from .actuators import async_set_config_field

_LOGGER = logging.getLogger(__name__)

async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up Mars Pro lights."""
    state = hass.data[DOMAIN][entry.entry_id]
    entities = []

    for dev in state["devices"]:
        ptype = dev["productType"]
        if ptype not in (DEVICE_IHUB10, DEVICE_CB43):
            continue
        actuators = ACTUATORS_IHUB10 if ptype == DEVICE_IHUB10 else ACTUATORS_CB43
        for act_name, (domain, label) in actuators.items():
            if domain == "light":
                entities.append(MarsProLight(state, dev, act_name, label))

    async_add_entities(entities)


class MarsProLight(LightEntity):
    """Dimmable light (RJ12 / 0-10V)."""

    _attr_color_mode = ColorMode.BRIGHTNESS
    _attr_supported_color_modes = {ColorMode.BRIGHTNESS}

    def __init__(self, state: dict, device_info: dict, actuator: str, label: str):
        self._state = state
        self._serial = device_info["serial"]
        self._model = device_info["model"]
        self._actuator = actuator
        self._attr_unique_id = f"marspro_{self._serial}_{actuator}_light"
        self._attr_name = f"{device_info['name']} {label}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self._serial)},
            name=device_info["name"],
            model=device_info["productType"],
            manufacturer="Mars Hydro",
        )

    @property
    def is_on(self):
        data = self._state["live_data"].get(self._serial, {})
        devsta = data.get("getDevSta", {}).get("data", {})
        act = devsta.get(self._actuator, {})
        return bool(act.get("on", 0))

    @property
    def brightness(self):
        data = self._state["live_data"].get(self._serial, {})
        devsta = data.get("getDevSta", {}).get("data", {})
        act = devsta.get(self._actuator, {})
        level = act.get("level", 0)
        return int(level * 255 / 100)  # 0-100 → 0-255

    @property
    def available(self):
        return self._serial in self._state["live_data"]

    async def async_turn_on(self, **kwargs):
        brightness = kwargs.get("brightness", 255)
        new_level = int(brightness * 100 / 255)
        new_level = max(5, min(100, round(new_level / 5) * 5))

        # Hysteresis: skip a re-send only when the light is ALREADY ON at
        # (almost) the same level. When the light is off, always send: the
        # old check also skipped while off, so a turn_on whose level matched
        # the last one sent (e.g. brightness 217 = 85 % every morning) was
        # silently dropped and no command was sent at all.
        last_level = getattr(self, "_last_sent_level", None)
        if self.is_on and last_level is not None and abs(new_level - last_level) < 5:
            return

        # Cancel pending debounce, re-arm for 500ms
        if hasattr(self, "_debounce") and self._debounce:
            self._debounce.cancel()

        async def _do_send():
            self._last_sent_level = new_level
            await async_set_config_field(
                self.hass, self._state, self._serial, self._model,
                ["device", self._actuator],
                {"mOnOff": 1, "mLevel": new_level},
            )

        self._debounce = self.hass.loop.call_later(0.5,
            lambda: self.hass.async_create_task(_do_send()))

    async def async_turn_off(self, **kwargs):
        # Off is expressed by the *absence* of mOnOff on this platform, so that
        # field is dropped while every other field of the object is preserved.
        await async_set_config_field(
            self.hass, self._state, self._serial, self._model,
            ["device", self._actuator],
            {"mLevel": 0},
            drop=("mOnOff",),
        )
        # A turned-off light has no level: forget the last one sent so the
        # next turn_on always emits a command (even with the same level and
        # even if stale telemetry still reports the light as on).
        self._last_sent_level = None
