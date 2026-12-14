"""Individual soil probes of a controller (`getDevSta.data.sensors`).

Nothing here touches Home Assistant, the network or the filesystem: it only
decides what a device frame *means*, so the logic can be exercised by doubles.

A controller with soil probes reports them twice in the same `getDevSta` frame:

* ``sensor`` carries ONE set of soil values (``tempSoil``, ``humiSoil``,
  ``ECSoil``). With several probes wired this is their average.
* ``sensors`` carries a list: that same average under the id ``"avg"``, then
  one entry per physical probe, keyed by the probe's own hardware id::

      "sensors": [
        {"id": "avg", "tempSoil": 22.6, "humiSoil": 0, "ECSoil": 0},
        {"id": "A1B2C3D4E5F60718", "type": 2, "typeCode": 47617, "mst_fw_ver": 4,
         "tempSoil": 23.1, "humiSoil": 0, "ECSoil": 0},
        {"id": "0F1E2D3C4B5A6978", "type": 2, "typeCode": 47617, "mst_fw_ver": 4,
         "tempSoil": 22, "humiSoil": 0, "ECSoil": 0}
      ]

Observed on an MH-IHUB10 (firmware 3.1) with two, then three soil probes (ids
replaced by made-up ones above): the ``sensor`` block matched the ``avg`` entry
exactly both times. The third probe was inserted in the middle of the list,
not appended, so a position in the list does not identify a probe. Only soil
probes have been seen there — ``type: 2`` is assumed to mean "soil probe"
because nothing else was wired, so an entry is recognised by the soil fields
it carries and not by its ``type``. A list entry without any soil field is
ignored rather than guessed at.
"""

# The entry that repeats the `sensor` block's averaged values.
AVERAGE_ID = "avg"

# Soil fields a probe entry can carry (same keys as in the `sensor` block).
SOIL_FIELDS = ("tempSoil", "humiSoil", "ECSoil")


def _is_number(value) -> bool:
    # bool is an int in Python; a flag is not a measurement.
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def soil_probes(devsta) -> dict[str, dict]:
    """Return ``{probe_id: entry}`` for every individual soil probe in a frame.

    `devsta` is the ``data`` object of a `getDevSta` reply. The average entry
    is left out (the `sensor` block already exposes it), and so is anything
    that does not look like a probe: the frame comes from a device, so every
    shape is checked instead of trusted.
    """
    if not isinstance(devsta, dict):
        return {}
    entries = devsta.get("sensors")
    if not isinstance(entries, list):
        return {}
    probes: dict[str, dict] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        probe_id = entry.get("id")
        if isinstance(probe_id, bool) or not isinstance(probe_id, (str, int)):
            continue
        probe_id = str(probe_id).strip()
        if not probe_id or probe_id.lower() == AVERAGE_ID:
            continue
        if not any(_is_number(entry.get(field)) for field in SOIL_FIELDS):
            continue
        probes[probe_id] = entry
    return probes


def probe_fields(entry: dict) -> tuple[str, ...]:
    """Soil fields this probe actually reports, in a fixed order."""
    return tuple(field for field in SOIL_FIELDS if _is_number(entry.get(field)))


def probe_value(devsta, probe_id: str, field: str):
    """Current value of one field of one probe, or None if it is not reported."""
    value = soil_probes(devsta).get(probe_id, {}).get(field)
    return value if _is_number(value) else None


def probe_label(probe_id: str) -> str:
    """Short, stable label for a probe: the last four characters of its id.

    A position in the list ("probe 1", "probe 2") would be shorter, but it
    shifts when a probe is unplugged, and the readings of one pot would then
    silently continue under the name of another. The hardware id does not move.
    """
    return probe_id[-4:].upper()
