"""Sensor platform for Mars Pro integration."""
import logging
from homeassistant.components.sensor import SensorEntity, SensorDeviceClass, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.entity import DeviceInfo
from .climate_config import TARGET_SENSORS, config_file, config_value, is_day_target
from .const import DOMAIN, MAX_PLAUSIBLE_A_RAW, SENSOR_FIELDS, SENSOR_CB43_EXTRA, SENSOR_NAMES, DEVICE_IHUB10, DEVICE_CB43

_LOGGER = logging.getLogger(__name__)

async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up Mars Pro sensors."""
    state = hass.data[DOMAIN][entry.entry_id]
    entities = []

    for dev in state["devices"]:
        serial = dev["serial"]
        ptype = dev["productType"]
        # Only controllers (iHub, CB43) have sensors. Lights have none.
        if ptype not in (DEVICE_IHUB10, DEVICE_CB43):
            continue
        # Common sensors (sensor block)
        for field, (dev_class, unit, _) in SENSOR_FIELDS.get("sensor", {}).items():
            entities.append(MarsProSensor(state, serial, dev, "sensor", field, dev_class, unit))

        # Outlet sensors (power)
        for field, (dev_class, unit, _) in SENSOR_FIELDS.get("outlet", {}).items():
            entities.append(MarsProSensor(state, serial, dev, "outlet", field, dev_class, unit))

        # Extra sensors: PPFD and the soil probes. Both controllers report them,
        # and only when the probes are actually wired — an iHub Pro exposing
        # them used to get no entity at all. Without the probes the fields are
        # simply absent and the entities stay unknown.
        for field, (dev_class, unit, _) in SENSOR_CB43_EXTRA.items():
            entities.append(MarsProSensor(state, serial, dev, "sensor", field, dev_class, unit))

        # Climate targets from the configuration file (environmental mode).
        for block, (name, unit, dev_class) in TARGET_SENSORS.items():
            entities.append(MarsProTargetSensor(state, serial, dev, block, name, unit, dev_class))

    async_add_entities(entities)


class MarsProSensor(SensorEntity):
    """Sensor for Mars Pro device data."""

    def __init__(self, state: dict, serial: str, device_info: dict, block: str, field: str, dev_class, unit):
        self._state = state
        self._serial = serial
        self._block = block
        self._field = field
        self._attr_unique_id = f"marspro_{serial}_{SENSOR_NAMES.get(field, field).lower().replace(' ', '_')}"
        self._attr_name = f"{device_info['name']} {SENSOR_NAMES.get(field, field)}"
        self._attr_native_unit_of_measurement = unit
        if dev_class:
            self._attr_device_class = dev_class
        if field == "energy":
            self._attr_state_class = SensorStateClass.TOTAL_INCREASING
        else:
            self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, serial)},
            name=device_info["name"],
            model=device_info["productType"],
            manufacturer="Mars Hydro",
        )

    @property
    def native_value(self):
        data = self._state["live_data"].get(self._serial, {})
        devsta = data.get("getDevSta", {}).get("data", {})
        block_data = devsta.get(self._block, {})
        val = block_data.get(self._field)
        if val is not None and self._field == "energy":
            return round(val / 1000.0, 3)  # Wh → kWh
        if val is not None and self._field == "aRms":
            # Reported in centiamps, not amps: 105 means 1.05 A. Taking it as
            # amps gives an impossible reading (105 A × 236 V = 24 kW on a
            # socket). See MAX_PLAUSIBLE_A_RAW in const.py for the derivation
            # and for why an implausible frame is dropped rather than shown.
            if val > MAX_PLAUSIBLE_A_RAW:
                return None
            return round(val / 100.0, 2)
        return val

    @property
    def available(self):
        return self._serial in self._state["live_data"]


class MarsProTargetSensor(SensorEntity):
    """The climate target the controller regulates to right now.

    State is the active target (day or night, as the controller itself decides
    through ``isDayEnvTarget``). The attributes carry both phases, the deadband
    and the resulting band, so automations and dashboards need no arithmetic.
    """

    def __init__(self, state: dict, serial: str, device_info: dict, block: str,
                 name: str, unit: str, dev_class):
        self._state = state
        self._serial = serial
        self._block = block
        self._attr_unique_id = f"marspro_{serial}_target_{block}"
        self._attr_name = f"{device_info['name']} {name}"
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = dev_class
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, serial)},
            name=device_info["name"],
            model=device_info["productType"],
            manufacturer="Mars Hydro",
        )

    def _get(self, field):
        return config_value(self._state, self._serial, "target", self._block, field)

    @property
    def native_value(self):
        day = is_day_target(self._state, self._serial)
        return self._get("targetNight" if day is False else "targetDay")

    @property
    def extra_state_attributes(self):
        day, night, band = self._get("targetDay"), self._get("targetNight"), self._get("deadband")
        attrs = {
            "target_day": day,
            "target_night": night,
            "deadband": band,
            "phase": {True: "day", False: "night"}.get(is_day_target(self._state, self._serial)),
        }
        if band is not None:
            for key, val in (("day", day), ("night", night)):
                if val is not None:
                    attrs[f"low_{key}"] = val - band
                    attrs[f"high_{key}"] = val + band
        window = config_file(self._state, self._serial).get("target", {}).get("dayTime") or {}
        for key in ("startTime", "endTime"):
            if isinstance(window.get(key), (int, float)):
                secs = int(window[key])
                attrs["day_start" if key == "startTime" else "day_end"] = f"{secs // 3600:02d}:{secs % 3600 // 60:02d}"
        return attrs

    @property
    def available(self):
        return self._get("targetDay") is not None
