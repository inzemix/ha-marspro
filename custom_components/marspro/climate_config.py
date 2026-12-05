"""Climate targets and alarm bands of a controller (`getConfigFile`).

The controller keeps the values the vendor app calls "environment settings" in
its configuration file, not in the live `getDevSta` frame:

* ``configFile.target`` — what environmental mode regulates to, per day/night
  phase, with a symmetric ``deadband`` (hysteresis)::

      {"dayTime": {"startTime": 61200, "endTime": 39600},   # s since midnight
       "temp": {"targetDay": 26, "targetNight": 24, "deadband": 2},
       "humi": {"targetDay": 72, "targetNight": 65, "deadband": 5}}

* ``configFile.alarm`` — per-sensor bands that raise an alarm when left::

      {"temp": {"vmin": 16, "vmax": 32}, "humi": {...}, "vpd": {"vmin": 0.4, "vmax": 1.7}}

Values are plain °C / % / kPa (verified on an MH-CB43, firmware 4.4: the app
showed 26 °C / 72 % for targetDay 26 / 72). There is no VPD *target* — VPD only
exists as an alarm band.

Writes go through `setConfigField` on the parent object (``["target", "temp"]``,
``["alarm", "vpd"]``) with the whole object, exactly like actuator writes,
because the broker replaces the object at keyPath instead of merging it.
"""

# How often the configuration is re-read so a change made in the vendor app
# shows up in Home Assistant. It rides on the existing MQTT connection.
CONFIG_POLL_SECONDS = 600

# Delay before reading the configuration back after a write.
CONFIG_VERIFY_DELAY = 2.0

# (section, block, field) -> (name, unit, min, max, step)
TARGET_NUMBERS = {
    ("target", "temp", "targetDay"): ("Target Temperature Day", "°C", 10, 40, 1),
    ("target", "temp", "targetNight"): ("Target Temperature Night", "°C", 10, 40, 1),
    ("target", "temp", "deadband"): ("Target Temperature Deadband", "°C", 1, 10, 1),
    ("target", "humi", "targetDay"): ("Target Humidity Day", "%", 20, 95, 1),
    ("target", "humi", "targetNight"): ("Target Humidity Night", "%", 20, 95, 1),
    ("target", "humi", "deadband"): ("Target Humidity Deadband", "%", 1, 20, 1),
    ("alarm", "temp", "vmin"): ("Alarm Temperature Min", "°C", 0, 50, 1),
    ("alarm", "temp", "vmax"): ("Alarm Temperature Max", "°C", 0, 50, 1),
    ("alarm", "humi", "vmin"): ("Alarm Humidity Min", "%", 0, 100, 1),
    ("alarm", "humi", "vmax"): ("Alarm Humidity Max", "%", 0, 100, 1),
    ("alarm", "vpd", "vmin"): ("Alarm VPD Min", "kPa", 0, 3, 0.1),
    ("alarm", "vpd", "vmax"): ("Alarm VPD Max", "kPa", 0, 3, 0.1),
}

# Active-target sensors: block -> (name, unit, device_class)
TARGET_SENSORS = {
    "temp": ("Target Temperature", "°C", "temperature"),
    "humi": ("Target Humidity", "%", "humidity"),
}


def config_file(state: dict, serial: str) -> dict:
    """The device's last known ``configFile`` mapping ({} when never read)."""
    reply = state.get("live_data", {}).get(serial, {}).get("getConfigFile")
    if not isinstance(reply, dict):
        return {}
    data = reply.get("data")
    if not isinstance(data, dict):
        return {}
    root = data.get("configFile", data)
    return root if isinstance(root, dict) else {}


def config_value(state: dict, serial: str, section: str, block: str, field: str):
    """One value from ``configFile.<section>.<block>.<field>``, or None."""
    node = config_file(state, serial).get(section, {})
    node = node.get(block, {}) if isinstance(node, dict) else {}
    return node.get(field) if isinstance(node, dict) else None


def is_day_target(state: dict, serial: str) -> bool | None:
    """Whether the controller currently regulates to the *day* targets.

    The live frame says so directly (``sensor.isDayEnvTarget``); that is the
    controller's own decision, so it is preferred over recomputing the window.
    """
    devsta = state.get("live_data", {}).get(serial, {}).get("getDevSta", {})
    sensor = (devsta.get("data") or {}).get("sensor") or {}
    flag = sensor.get("isDayEnvTarget")
    return None if flag is None else bool(flag)
