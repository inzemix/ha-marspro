"""Growth plan of a controller: read it, and replace it as a whole.

A plan made in the Mars Pro app lives in the controller itself, next to the
manual targets, and the controller walks through its stages on its own::

    configFile.plan = {
        "enabled": 1, "label": "test",
        "stage": [{
            "label": "seeding",
            "startDate": 132779022, "endDate": 132841740,  # packed, inclusive
            "alarmDate": 1799737200,                       # epoch seconds
            "light1": {"modeType": 1}, "light2": {"modeType": 1},
            "target": {
                "dayTime": {"startTime": 28800, "endTime": 72000},
                "temp": {"targetDay": 24, "targetNight": 24, "deadband": 3},
                "humi": {...}, "co2": {...}, "vpd": {...}}}]}

A packed date is ``(year << 16) | (month << 8) | day``.

The write is `setConfigField` on ``["plan"]`` with the whole object, because the
broker replaces the object at keyPath instead of merging it. A plan regulates a
real climate, so the write is strict: nothing is sent unless the controller has
just answered a read and already holds a plan of the same shape, and the
configuration is read again afterwards.

No Home Assistant import here, so everything can be exercised by doubles.
"""
import asyncio
import copy
import datetime

from .actuators import _config_root
from .climate_config import CONFIG_VERIFY_DELAY, TARGET_NUMBERS
from .const import DEVICE_IHUB10

# Controllers whose plan write has been validated on real hardware. Reading is
# safe on every controller.
PLAN_WRITABLE_TYPES = (DEVICE_IHUB10,)

READ_TIMEOUT = 6.0
ACK_TIMEOUT = 10.0

MAX_STAGES = 16
MAX_LABEL = 32
REQUIRED_TARGETS = ("temp", "humi")

# (block, field) -> (lowest, highest). A plan also has a VPD target, which the
# manual targets do not; its range is the one of the VPD alarm band.
TARGET_BOUNDS = {
    (block, field): (low, high)
    for (section, block, field), (_, _, low, high, _) in TARGET_NUMBERS.items()
    if section == "target"
}
TARGET_BOUNDS.update({("vpd", field): (0, 3) for field in ("targetDay", "targetNight", "deadband")})


class PlanError(Exception):
    """The plan could not be read, or was refused before anything was sent.

    ``code`` names the reason for a caller that shows its own message.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def unpack_date(value) -> datetime.date | None:
    """``(year << 16) | (month << 8) | day`` -> date, or None if it is not one."""
    if not _is_int(value) or value <= 0:
        return None
    try:
        return datetime.date(value >> 16, (value >> 8) & 0xFF, value & 0xFF)
    except ValueError:
        return None


def _label_problems(value, where: str) -> list[str]:
    if not isinstance(value, str) or not value.strip():
        return [f"{where}: label is missing"]
    if len(value) > MAX_LABEL:
        return [f"{where}: label is longer than {MAX_LABEL} characters"]
    return []


def _target_problems(target, where: str) -> list[str]:
    if not isinstance(target, dict):
        return [f"{where}: target is missing"]
    problems = [f"{where}: target.{name} is missing"
                for name in REQUIRED_TARGETS if target.get(name) is None]
    for (name, field), (low, high) in TARGET_BOUNDS.items():
        block = target.get(name)
        if block is None:
            continue
        if not isinstance(block, dict):
            block = {}
        value = block.get(field)
        if not _is_number(value) or not low <= value <= high:
            problems.append(f"{where}: target.{name}.{field} = {value!r} is not within {low}-{high}")
    day = target.get("dayTime")
    if not isinstance(day, dict):
        return problems + [f"{where}: target.dayTime is missing"]
    for field in ("startTime", "endTime"):
        value = day.get(field)
        if not _is_int(value) or not 0 <= value <= 86400:
            problems.append(f"{where}: target.dayTime.{field} = {value!r} is not seconds since midnight")
    return problems


def _stage_problems(stage: dict, where: str) -> list[str]:
    problems = _label_problems(stage.get("label"), where)
    start, end = unpack_date(stage.get("startDate")), unpack_date(stage.get("endDate"))
    if start is None or end is None:
        problems.append(f"{where}: startDate/endDate are not packed dates")
    elif end < start:
        problems.append(f"{where}: ends before it starts")
    alarm = stage.get("alarmDate")
    if not _is_int(alarm) or alarm <= 0:
        problems.append(f"{where}: alarmDate is missing")
    for light in ("light1", "light2"):
        if light in stage and not isinstance(stage[light], dict):
            problems.append(f"{where}: {light} is not an object")
    return problems + _target_problems(stage.get("target"), where)


def plan_problems(plan: dict, current: dict) -> list[str]:
    """Everything that makes ``plan`` unfit to replace ``current``; [] when fine.

    A stage the controller already holds is not judged: a value the device
    itself considers valid must never block a change made somewhere else.
    """
    problems = []
    if set(plan) != set(current):
        problems.append(f"the plan has fields {sorted(plan)} but the controller's has {sorted(current)}")
    if not _is_int(plan.get("enabled")) or plan["enabled"] not in (0, 1):
        problems.append("enabled must be 0 or 1")
    if plan.get("label") != current.get("label"):
        problems += _label_problems(plan.get("label"), "plan")
    stages = plan.get("stage")
    if not isinstance(stages, list) or not stages:
        return problems + ["the plan has no stages"]
    held = current.get("stage")
    held = held if isinstance(held, list) else []
    if stages == held:
        return problems
    if len(stages) > MAX_STAGES:
        return problems + [f"the plan has more than {MAX_STAGES} stages"]
    previous_end = None
    for index, stage in enumerate(stages, 1):
        where = f"stage {index}"
        if not isinstance(stage, dict):
            problems.append(f"{where}: not an object")
            continue
        if stage not in held:
            problems += _stage_problems(stage, where)
        start, end = unpack_date(stage.get("startDate")), unpack_date(stage.get("endDate"))
        if start and previous_end and start <= previous_end:
            problems.append(f"{where}: starts before the previous stage has ended")
        previous_end = end or previous_end
    return problems


def differences(before, after, path=()) -> list[dict]:
    """Every value that differs between two JSON values, as path/before/after."""
    if isinstance(before, dict) and isinstance(after, dict):
        pairs = [(key, before.get(key, "<absent>"), after.get(key, "<absent>"))
                 for key in sorted(set(before) | set(after), key=str)]
    elif isinstance(before, list) and isinstance(after, list) and len(before) == len(after):
        pairs = [(index, *pair) for index, pair in enumerate(zip(before, after))]
    else:
        return [] if before == after else [{"path": list(path), "before": before, "after": after}]
    return [item for key, old, new in pairs for item in differences(old, new, (*path, key))]


async def _read_config(mqtt, serial: str, model: str) -> dict:
    """A fresh ``configFile`` from the device. Never the cached copy."""
    reply = await mqtt.request(serial, model, "getConfigFile", {"pid": serial}, timeout=READ_TIMEOUT)
    return copy.deepcopy(_config_root(reply))


def _plan_of(root: dict) -> dict | None:
    plan = root.get("plan")
    return plan if isinstance(plan, dict) else None


async def _read_run_state(mqtt, serial: str, model: str) -> dict | None:
    """The ``plan`` block of the live frame (is it running, days left), or None."""
    reply = await mqtt.request(serial, model, "getDevSta", {"pid": serial}, timeout=READ_TIMEOUT)
    data = reply.get("data") if isinstance(reply, dict) else None
    run = data.get("plan") if isinstance(data, dict) else None
    return run if isinstance(run, dict) else None


async def async_read_plan(mqtt, serial: str, model: str) -> dict:
    """The plan the controller holds (None without one), its manual targets and run state."""
    root = await _read_config(mqtt, serial, model)
    if not root:
        raise PlanError("no_reply", "the device did not answer the configuration read")
    target = root.get("target")
    return {
        "plan": _plan_of(root),
        "target": target if isinstance(target, dict) else None,
        "run": await _read_run_state(mqtt, serial, model),
    }


async def async_write_plan(mqtt, serial: str, model: str, plan: dict,
                           if_current: dict | None = None, dry_run: bool = False) -> dict:
    """Replace the controller's plan with ``plan`` and report what it stored.

    ``if_current`` is the plan the caller last read: if the controller holds
    something else by now (changed in the vendor app), nothing is written.
    """
    root = await _read_config(mqtt, serial, model)
    if not root:
        raise PlanError("no_reply", "the device did not answer the configuration read; nothing was written")
    before = _plan_of(root)
    if before is None:
        raise PlanError("no_plan", "the controller holds no plan yet; create one in the Mars Pro app first")
    if if_current is not None and if_current != before:
        raise PlanError("changed", "the controller no longer holds the plan given in if_current; nothing was written")
    if problems := plan_problems(plan, before):
        raise PlanError("invalid", "nothing was written: " + "; ".join(problems[:6]))

    result = {"dry_run": dry_run, "would_change": differences(before, plan)}
    if dry_run:
        return result

    ack = await mqtt.request(serial, model, "setConfigField",
                             {"pid": serial, "keyPath": ["plan"], "plan": plan}, timeout=ACK_TIMEOUT)
    await asyncio.sleep(CONFIG_VERIFY_DELAY)
    after = _plan_of(await _read_config(mqtt, serial, model))
    result.update({
        "acknowledged": ack is not None,
        "ack_code": ack.get("code") if isinstance(ack, dict) else None,
        "read_back": after is not None,
        "stored_as_sent": after == plan if after is not None else None,
        "plan": after,
    })
    if after is not None:
        result["differs_from_sent"] = differences(plan, after)
        result["run"] = await _read_run_state(mqtt, serial, model)
    return result
