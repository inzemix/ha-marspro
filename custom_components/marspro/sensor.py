"""Sensor platform for Mars Pro integration."""
import logging
from datetime import timedelta
from homeassistant.components.sensor import SensorEntity, SensorDeviceClass, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.event import async_track_time_interval
from .climate_config import TARGET_SENSORS, config_file, config_value, is_day_target
from .const import DOMAIN, MAX_PLAUSIBLE_A_RAW, SENSOR_FIELDS, SENSOR_CB43_EXTRA, SENSOR_NAMES, DEVICE_IHUB10, DEVICE_CB43
from .soil_probes import probe_fields, probe_label, probe_value, soil_probes

_LOGGER = logging.getLogger(__name__)

# How often the frames are checked for a soil probe that has no entity yet.
# Probes are only known once a device has answered, and one can be plugged in
# at any time, so their entities cannot all be created at setup.
SOIL_PROBE_SCAN_INTERVAL = timedelta(seconds=30)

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

    # Individual soil probes (`sensors` list). The soil entities above read the
    # `sensor` block, which is the average once several probes are wired; each
    # physical probe additionally gets its own entities here, as soon as a
    # frame names it.
    known: set[tuple[str, str, str]] = set()

    @callback
    def discover_soil_probes(now=None) -> None:
        new = []
        for dev in state["devices"]:
            if dev["productType"] not in (DEVICE_IHUB10, DEVICE_CB43):
                continue
            serial = dev["serial"]
            for probe_id, probe in soil_probes(_devsta(state, serial)).items():
                for field in probe_fields(probe):
                    if (serial, probe_id, field) in known:
                        continue
                    known.add((serial, probe_id, field))
                    dev_class, unit, _ = SENSOR_CB43_EXTRA[field]
                    new.append(MarsProSoilProbeSensor(
                        state, serial, dev, probe_id, field, dev_class, unit))
        if new:
            _LOGGER.debug("Mars Pro: %d soil probe entit(y/ies) added", len(new))
            async_add_entities(new)

    discover_soil_probes()
    entry.async_on_unload(
        async_track_time_interval(hass, discover_soil_probes, SOIL_PROBE_SCAN_INTERVAL)
    )


def _devsta(state: dict, serial: str) -> dict:
    """The `data` object of the device's last getDevSta frame ({} if none yet)."""
    return state["live_data"].get(serial, {}).get("getDevSta", {}).get("data") or {}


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


class MarsProSoilProbeSensor(SensorEntity):
    """One value of one physical soil probe (`sensors` list of getDevSta).

    Named after the probe's hardware id, not its position in the list: the
    position shifts when a probe is unplugged, the id does not.
    """

    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, state: dict, serial: str, device_info: dict, probe_id: str,
                 field: str, dev_class, unit):
        self._state = state
        self._serial = serial
        self._probe_id = probe_id
        self._field = field
        # "Soil Temperature" -> "Soil Probe 0718 Temperature"
        label = SENSOR_NAMES[field].replace("Soil ", f"Soil Probe {probe_label(probe_id)} ", 1)
        slug = SENSOR_NAMES[field].lower().replace(" ", "_")
        self._attr_unique_id = f"marspro_{serial}_probe_{probe_id.lower()}_{slug}"
        self._attr_name = f"{device_info['name']} {label}"
        self._attr_native_unit_of_measurement = unit
        if dev_class:
            self._attr_device_class = dev_class
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, serial)},
            name=device_info["name"],
            model=device_info["productType"],
            manufacturer="Mars Hydro",
        )

    @property
    def native_value(self):
        return probe_value(_devsta(self._state, self._serial), self._probe_id, self._field)

    @property
    def extra_state_attributes(self):
        return {"probe_id": self._probe_id}

    @property
    def available(self):
        # A probe that left the list is unplugged or out of reach: its last
        # value must not linger as if it were still being measured.
        return self._probe_id in soil_probes(_devsta(self._state, self._serial))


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
        attrs = {"target_day": day, "target_night": night, "deadband": band}
        phase = is_day_target(self._state, self._serial)
        if phase is not None:
            attrs["phase"] = "day" if phase else "night"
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
