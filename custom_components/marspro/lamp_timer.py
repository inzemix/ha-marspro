"""The lamp's own schedule (`configFile.device.light.timePeriod`).

A list of periods, of which the vendor app fills the first one::

    {"enabled": 1, "startTime": 57600, "endTime": 14400,   # s since midnight
     "weekmask": 127, "brightness": 100}

The lamp follows it while the light is in Timer mode. It is separate from
`target.dayTime`, which selects the day or night climate targets.
"""
from homeassistant.exceptions import HomeAssistantError

from .actuators import CONFIG_READ_TIMEOUT, async_write_and_read_back
from .climate_config import config_file

LIGHT_PATH = ["device", "light"]


def lamp_periods(state: dict, serial: str) -> list | None:
    """The schedule from the last configuration read, or None without one."""
    light = (config_file(state, serial).get("device") or {}).get("light")
    periods = light.get("timePeriod") if isinstance(light, dict) else None
    if isinstance(periods, list) and periods and isinstance(periods[0], dict):
        return periods
    return None


async def async_set_lamp_timer(hass, state: dict, serial: str, model: str,
                               field: str, value: int) -> None:
    """Change one field of the first period; everything else is kept."""
    # `timePeriod` is a list, so it is sent whole: start from a fresh read.
    mqtt = state.get("mqtt")
    reply = await mqtt.request(serial, model, "getConfigFile", {"pid": serial},
                               timeout=CONFIG_READ_TIMEOUT) if mqtt else None
    periods = lamp_periods(state, serial) if reply else None
    if periods is None:
        raise HomeAssistantError(
            f"{serial} did not report a lamp schedule; {field} was not changed."
        )
    await async_write_and_read_back(
        hass, state, serial, model, LIGHT_PATH,
        {"timePeriod": [{**periods[0], field: value}, *periods[1:]]},
    )
