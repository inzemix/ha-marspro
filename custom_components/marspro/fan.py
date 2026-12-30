"""Fan platform for Mars Pro integration."""
import logging
from homeassistant.components.fan import FanEntity, FanEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.entity import DeviceInfo
from .const import (
    DOMAIN,
    ACTUATORS_IHUB10,
    ACTUATORS_CB43,
    DEVICE_IHUB10,
    DEVICE_CB43,
    FAN_ANGLE_TO_SHAKE,
    FAN_PRESET_NATURAL,
    FAN_PRESET_NORMAL,
)
from .actuators import async_set_config_field, async_write_and_read_back
from .climate_config import WRITABLE_TYPES, config_file

_LOGGER = logging.getLogger(__name__)

async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up Mars Pro fans."""
    state = hass.data[DOMAIN][entry.entry_id]
    entities = []

    for dev in state["devices"]:
        ptype = dev["productType"]
        if ptype not in (DEVICE_IHUB10, DEVICE_CB43):
            continue
        actuators = ACTUATORS_IHUB10 if ptype == DEVICE_IHUB10 else ACTUATORS_CB43
        for act_name, (domain, label) in actuators.items():
            if domain == "fan":
                entities.append(MarsProFan(state, dev, act_name, label))

    async_add_entities(entities)


class MarsProFan(FanEntity):
    """Fan (inline blower, oscillating)."""

    # TURN_ON / TURN_OFF are advertised because the service calls are refused
    # by Home Assistant otherwise, even though the methods below exist: a
    # `fan.turn_on` on this entity used to raise "does not support action
    # fan.turn_on" and aborted the calling automation mid-way (any post-outage
    # resync sequence died there, leaving lights and blower unrestored).
    _attr_supported_features = (
        FanEntityFeature.SET_SPEED
        | FanEntityFeature.TURN_ON
        | FanEntityFeature.TURN_OFF
    )

    def __init__(self, state: dict, device_info: dict, actuator: str, label: str):
        self._state = state
        self._serial = device_info["serial"]
        self._model = device_info["model"]
        self._actuator = actuator
        # Swing and natural wind exist on the oscillating fan only, and writing
        # them is limited to the controllers it was tested on.
        self._has_options = (actuator == "fan"
                             and device_info["productType"] in WRITABLE_TYPES)
        if self._has_options:
            self._attr_supported_features |= (
                FanEntityFeature.OSCILLATE | FanEntityFeature.PRESET_MODE
            )
            self._attr_preset_modes = [FAN_PRESET_NORMAL, FAN_PRESET_NATURAL]
        self._attr_unique_id = f"marspro_{self._serial}_{actuator}_fan"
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
    def percentage(self):
        data = self._state["live_data"].get(self._serial, {})
        devsta = data.get("getDevSta", {}).get("data", {})
        act = devsta.get(self._actuator, {})
        return int(act.get("level", 0))

    @property
    def speed_count(self):
        return 10 if "fan" in self._actuator else 100

    @property
    def available(self):
        return self._serial in self._state["live_data"]

    async def async_turn_on(self, percentage=None, preset_mode=None, **kwargs):
        """Allume l'actionneur et applique la vitesse.

        ``preset_mode`` is accepted but ignored (no preset is advertised). The
        signature MUST take ``(percentage, preset_mode)`` **positionally**: that
        is how Home Assistant's ``fan.turn_on`` service calls the entity
        (``components/fan/__init__.py``, ``async_handle_turn_on_service``:
        ``await self.async_turn_on(percentage, preset_mode, **kwargs)``). With
        only ``(percentage=None, **kwargs)`` the call raised a TypeError, i.e.
        HTTP 500 — advertising the feature was not enough to make it usable.
        """
        level = percentage if percentage is not None else 50
        await async_set_config_field(
            self.hass, self._state, self._serial, self._model,
            ["device", self._actuator],
            {"mOnOff": 1, "mLevel": int(level)},
        )

    async def async_turn_off(self, **kwargs):
        await async_set_config_field(
            self.hass, self._state, self._serial, self._model,
            ["device", self._actuator],
            {"mLevel": 0},
            drop=("mOnOff",),
        )

    async def async_set_percentage(self, percentage: int):
        await self.async_turn_on(percentage=percentage)

    def _options(self) -> dict | None:
        """The fan's configuration block, or None until it has been read."""
        block = (config_file(self._state, self._serial).get("device") or {}).get("fan")
        return block if self._has_options and isinstance(block, dict) else None

    async def _write_option(self, changes: dict | None = None, drop: tuple = ()) -> None:
        await async_write_and_read_back(
            self.hass, self._state, self._serial, self._model,
            ["device", "fan"], changes, drop,
        )

    @property
    def oscillating(self) -> bool | None:
        block = self._options()
        return None if block is None else bool(block.get("shakeLevel"))

    @property
    def preset_mode(self) -> str | None:
        block = self._options()
        if block is None:
            return None
        return FAN_PRESET_NATURAL if block.get("natural") else FAN_PRESET_NORMAL

    async def async_oscillate(self, oscillating: bool) -> None:
        """Start or stop the swing; the angle is chosen with the select entity."""
        if not oscillating:
            await self._write_option(drop=("shakeLevel",))
        elif not self.oscillating:
            await self._write_option({"shakeLevel": FAN_ANGLE_TO_SHAKE["90°"]})

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        if preset_mode == FAN_PRESET_NATURAL:
            await self._write_option({"natural": 1})
        else:
            await self._write_option(drop=("natural",))
