"""Mars Pro integration for Home Assistant."""
import logging
import os
import time
from datetime import datetime, timedelta, timezone

import voluptuous as vol
from aiohttp import web

from homeassistant.components import persistent_notification
from homeassistant.components.http import HomeAssistantView
from homeassistant.components.http.auth import async_sign_path
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.const import Platform, __version__ as HA_VERSION
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    ServiceValidationError,
    Unauthorized,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.loader import async_get_integration

from .const import (
    ALARM_FEED_PATH,
    DEVICE_IHUB10,
    DOMAIN,
    EVENT_ALARM,
    KNOWN_NO_ENTITY_TYPES,
    MASTER_OUTLET,
    MQTT_HOST,
    REPORT_FILENAME,
    SERVICE_FETCH_ALARM_FEED,
    SERVICE_GENERATE_REPORT,
    SERVICE_GET_PLAN,
    SERVICE_SET_PLAN,
    SUPPORTED_TYPES,
)
from .api import AuthError, MarsProAPI, parse_alarm_feed
from .alarms import AlarmTracker, alarm_snapshot, resolve_alarm_cause
from .climate_config import CONFIG_POLL_SECONDS, config_file, missing_blocks
from .growth_plan import PLAN_WRITABLE_TYPES, PlanError, async_read_plan, async_write_plan
from .mqtt_client import MarsProMQTT
from .probe import build_report, probe_device
from .wake import WakeTracker

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.SENSOR, Platform.SWITCH, Platform.LIGHT, Platform.FAN, Platform.BINARY_SENSOR,
             Platform.NUMBER]

ISSUES_URL = "https://github.com/inzemix/ha-marspro/issues/new"

UNSUPPORTED_NOTIFICATION_ID = f"{DOMAIN}_unsupported_devices"

# How long the notification's report link stays valid.
REPORT_LINK_TTL = timedelta(days=7)

# The automatic scan waits this long for each device to answer.
AUTO_SCAN_WAIT_SECONDS = 12

SERVICE_GENERATE_REPORT_SCHEMA = vol.Schema(
    {
        vol.Optional("include_supported", default=False): cv.boolean,
        vol.Optional("test_writes", default=False): cv.boolean,
        vol.Optional("wait_seconds", default=12): vol.All(
            vol.Coerce(int), vol.Range(min=3, max=60)
        ),
    }
)

# Read-only diagnostic: the cloud's server-side alarm log. One page by default.
SERVICE_FETCH_ALARM_FEED_SCHEMA = vol.Schema(
    {
        vol.Optional("page", default=1): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=20)
        ),
    }
)

# Growth plan of a controller (see growth_plan.py).
SERVICE_GET_PLAN_SCHEMA = vol.Schema({vol.Optional("serial"): cv.string})
SERVICE_SET_PLAN_SCHEMA = vol.Schema(
    {
        vol.Optional("serial"): cv.string,
        vol.Required("plan"): dict,
        vol.Optional("if_current"): dict,
        vol.Optional("dry_run", default=False): cv.boolean,
    }
)

# Short, actionable notification texts. The report itself lives behind the link.
MESSAGES = {
    "en": {
        "title": "Mars Pro — unsupported device",
        "ready": (
            "**{names}** — found on your Mars Pro account, but not supported by this "
            "integration yet, so it does not appear in Home Assistant.\n\n"
            "A read-only diagnostic report was generated automatically:\n"
            "[📄 Open the report]({link})\n\n"
            "Send it to us so support can be added:\n"
            "[Open an issue on GitHub]({issues})\n\n"
            "_No command was sent to the device: the report only asks it to "
            "describe itself._"
        ),
        "failed": (
            "**{names}** — found on your Mars Pro account, but not supported by this "
            "integration yet.\n\n"
            "The automatic diagnostic could not be completed ({error}). You can retry "
            "it from **Developer tools → Actions** with `{service}`.\n\n"
            "_No command was sent to the device._"
        ),
        "nothing_to_report": (
            "Every device on this Mars Pro account is already supported — there is "
            "nothing to report.\n\n"
            "To get a report anyway (for example to attach it to an issue), run "
            "`marspro.generate_device_report` again with **include_supported: true**."
        ),
        "manual_ready": (
            "Report generated for **{names}**:\n"
            "[📄 Open the report]({link})\n\n"
            "Send it to us so support can be added:\n"
            "[Open an issue on GitHub]({issues})"
        ),
    },
    "fr": {
        "title": "Mars Pro — appareil non pris en charge",
        "ready": (
            "**{names}** — trouvé sur votre compte Mars Pro, mais pas encore pris en "
            "charge par cette intégration : il n'apparaît donc pas dans Home "
            "Assistant.\n\n"
            "Un rapport de diagnostic (lecture seule) a été généré automatiquement :\n"
            "[📄 Ouvrir le rapport]({link})\n\n"
            "Envoyez-le nous pour que le support puisse être ajouté :\n"
            "[Ouvrir une issue GitHub]({issues})\n\n"
            "_Aucun ordre n'a été envoyé à l'appareil : le rapport se contente de lui "
            "demander de se décrire._"
        ),
        "failed": (
            "**{names}** — trouvé sur votre compte Mars Pro, mais pas encore pris en "
            "charge par cette intégration.\n\n"
            "Le diagnostic automatique n'a pas pu aboutir ({error}). Vous pouvez le "
            "relancer depuis **Outils de développement → Actions** avec "
            "`{service}`.\n\n"
            "_Aucun ordre n'a été envoyé à l'appareil._"
        ),
        "nothing_to_report": (
            "Tous les appareils de ce compte Mars Pro sont déjà pris en charge — il n'y "
            "a rien à signaler.\n\n"
            "Pour obtenir quand même un rapport (par exemple pour le joindre à une "
            "issue), relancez `marspro.generate_device_report` avec "
            "**include_supported: true**."
        ),
        "manual_ready": (
            "Rapport généré pour **{names}** :\n"
            "[📄 Ouvrir le rapport]({link})\n\n"
            "Envoyez-le nous pour que le support puisse être ajouté :\n"
            "[Ouvrir une issue GitHub]({issues})"
        ),
    },
}


class MarsProReportView(HomeAssistantView):
    """Serve the generated device support report.

    Authentication is required, but the integration hands the user a *signed*
    URL (`async_sign_path`), so the link in the notification works without an
    Authorization header while remaining private and expiring after a week.
    """

    url = "/api/marspro/device_report"
    name = "api:marspro:device_report"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        """Return the report as plain text."""
        hass: HomeAssistant = request.app["hass"]
        path = hass.config.path(REPORT_FILENAME)
        if not await hass.async_add_executor_job(os.path.exists, path):
            return self.json_message(
                "No device report has been generated yet.", status_code=404
            )
        content = await hass.async_add_executor_job(_read_report, path)
        return web.Response(text=content, content_type="text/plain", charset="utf-8")


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Mars Pro from a config entry."""
    email = entry.data["email"]
    password = entry.data["password"]

    api = MarsProAPI(email, password)
    # The Mars Hydro cloud occasionally answers 502/503 or times out. Without
    # ConfigEntryNotReady such a hiccup would leave the integration permanently
    # failed (entities unavailable) until a manual reload/restart. Only a
    # genuine credential problem triggers a reauth flow.
    try:
        await hass.async_add_executor_job(api.login)
    except AuthError as err:
        raise ConfigEntryAuthFailed(f"Mars Pro rejected the credentials: {err}") from err
    except Exception as err:
        raise ConfigEntryNotReady(f"Cannot reach the Mars Pro cloud API: {err}") from err

    try:
        devices = await hass.async_add_executor_job(api.fetch_devices)
    except Exception as err:
        raise ConfigEntryNotReady(
            f"Cannot fetch devices from the Mars Pro cloud: {err}"
        ) from err

    if not devices:
        _LOGGER.error("No devices found for account %s", email)
        return False

    # Entities are only created for the controller types below (see the platform
    # modules). A type we do not know at all is probed automatically, read-only,
    # so support can be added — that is the whole point of this diagnostic.
    #
    # Types listed in KNOWN_NO_ENTITY_TYPES are deliberately NOT probed on
    # startup any more. Probing opens a second connection to the vendor's MQTT
    # broker for a device that already works in the vendor app, and an
    # unsupported device does not justify risking a working setup: one user
    # reported losing dimming control in the Mars Hydro app right after a
    # release that started probing his device. The report can still be produced
    # on demand with the marspro.generate_device_report action.
    unsupported: list[dict] = []
    for d in devices:
        ptype = d["productType"]
        if ptype in SUPPORTED_TYPES:
            _LOGGER.info(
                "Mars Pro: discovered device '%s' serial=%s productType=%s model=%s",
                d["name"], d["serial"], ptype, d["model"],
            )
        elif ptype in KNOWN_NO_ENTITY_TYPES:
            _LOGGER.info(
                "Mars Pro: device '%s' (productType=%s, serial=%s) is a %s — no "
                "entities by design, and not probed automatically. Run the %s "
                "action if you want a diagnostic report.",
                d["name"], ptype, d["serial"], KNOWN_NO_ENTITY_TYPES[ptype],
                f"{DOMAIN}.{SERVICE_GENERATE_REPORT}",
            )
        else:
            unsupported.append(d)
            _LOGGER.warning(
                "Mars Pro: UNSUPPORTED device '%s' (productType=%s, serial=%s) — "
                "probing it now (read-only) so support can be added.",
                d["name"], ptype, d["serial"],
            )

    # Shared state between platforms
    state = {
        "devices": devices,
        "live_data": {},
        "mqtt": None,
        "alarms": {},
        "alarm_field_seen": {},
    }

    # Device alarms (issue #5). `alarmLast` is sticky, so only a change of its id
    # is news: AlarmTracker turns that into one event per alarm, and the first
    # frame of each device only sets the baseline.
    alarm_events = AlarmTracker()
    device_names = {d["serial"]: d["name"] for d in devices}
    device_models = {d["serial"]: d["model"] for d in devices}

    def _fire_alarm(payload: dict) -> None:
        try:
            data_out = dict(payload)
            data_out["name"] = device_names.get(payload.get("serial"), payload.get("serial"))
            hass.bus.async_fire(EVENT_ALARM, data_out)
        except Exception:  # noqa: BLE001 — never break the message pipeline
            _LOGGER.debug("Mars Pro: could not fire %s", EVENT_ALARM, exc_info=True)

    async def _async_emit_alarm(serial: str, payload: dict) -> None:
        """Ask the hub for the alarm's cause, then fire the event.

        `alarmLast` says which device alarmed but not why; the hub's own
        `getAlarmLog` does carry the cause (issue #5: alarmType 5 = water bucket
        full). The event fires even if the device never answers — the alarm
        matters more than its cause, and a missing cause is better than a late
        notification.
        """
        try:
            payload = await resolve_alarm_cause(
                mqtt, serial, device_models.get(serial, ""), payload
            )
        except Exception:  # noqa: BLE001 — never lose an alarm to a probe
            _LOGGER.debug("Mars Pro: could not resolve the alarm cause", exc_info=True)
        _fire_alarm(payload)

    # --- Waking an iHub up after an outage ---------------------------------
    # An iHub that reports masterOn=0 ignores every actuator command. The wake
    # used to be attempted only when OUR MQTT client reconnected, but after a
    # power outage we come back first: on 2026-10-10 Home Assistant logged in at
    # 12:42:57 and the iHub only reappeared at 12:43:29, so the command was
    # published into the void, never retried, and the cabinet stayed dark for
    # two hours. The wake is now driven by what the DEVICE reports, and it is
    # verified instead of fired blindly. Policy: wake.py (doubles-tested).
    ihubs = {d["serial"]: d for d in devices if d["productType"] == DEVICE_IHUB10}
    wake = WakeTracker()

    def _master_on(serial: str) -> bool:
        outlet = (state["live_data"].get(serial, {})
                  .get("getDevSta", {}).get("data", {}).get("outlet", {}))
        return bool(outlet.get("masterOn", 0))

    def wake_ihub(dev: dict, attempt: int) -> None:
        """Ask an iHub to wake up (masterOn=1) and check that it actually did.

        The device applies a command with a delay of up to a minute, so an
        immediate negative check does not mean the command was lost: the wake is
        repeated a few times, spaced out, and given up cleanly (the vendor app
        remains the last resort).
        """
        serial = dev["serial"]
        if _master_on(serial):
            _LOGGER.warning(
                "Mars Pro: iHub %s is awake (masterOn=1) after %d wake attempt(s)",
                serial, attempt,
            )
            wake.next_delay(serial, True)
            return
        _LOGGER.warning(
            "Mars Pro: iHub %s reports masterOn=0 — waking it up (attempt %d); in "
            "that state it ignores every actuator command.", serial, attempt,
        )
        mqtt.publish(serial, dev["model"], "setOutlet",
                     {"pid": serial, "num": MASTER_OUTLET, "on": 1})
        mqtt.publish(serial, dev["model"], "getDevSta", {"pid": serial})
        delay = wake.next_delay(serial, False)
        if delay is None:
            _LOGGER.warning(
                "Mars Pro: iHub %s still reports masterOn=0 after %d attempt(s) — "
                "giving up (the vendor app can still wake it).", serial, attempt,
            )
            return
        if timer := state.get("_wake_timer"):
            timer.cancel()
        state["_wake_timer"] = hass.loop.call_later(
            delay, lambda: wake_ihub(dev, attempt + 1)
        )

    def consider_wake(serial: str) -> None:
        """Start a wake sequence if this iHub just came back and is asleep."""
        dev = ihubs.get(serial)
        if dev is None:
            return  # never write to hardware we do not understand
        if serial in state.get("_master_off_by_user", ()):
            # The master was switched off on purpose from Home Assistant: that
            # deliberate choice is not overridden.
            return
        if wake.observe(serial, time.monotonic(), _master_on(serial)):
            wake_ihub(dev, 1)

    def on_mqtt_message(topic: str, data: dict):
        """Handle incoming MQTT messages."""
        if not isinstance(data, dict):
            return
        method = data.get("method", "")
        if method not in ("getDevSta", "getConfigFile", "getSysSta"):
            # Not something we understand — a push we never asked for, maybe. A
            # beta once wrote these to a file to learn their shape; the question
            # is answered, so a stable release only leaves a DEBUG trace (INFO
            # from a custom integration is invisible in HA anyway).
            _LOGGER.debug("Mars Pro: unhandled MQTT method %r on %s", method, topic)
            return
        # Extract serial from topic: MHPRO/{model}/API/UP/{serial}
        parts = topic.split("/")
        if len(parts) >= 5:
            serial = parts[4]
            dev_state = state["live_data"].get(serial, {})
            dev_state[method] = data
            state["live_data"][serial] = dev_state
            if method == "getDevSta":
                dev_data = data.get("data") or {}
                snapshot = alarm_snapshot(dev_data)
                state["alarms"][serial] = snapshot
                if snapshot:
                    # This device really does report per-actuator faults, so the
                    # binary sensor's "off" means "no fault" and not "blind spot".
                    state["alarm_field_seen"][serial] = True
                if alarm_payload := alarm_events.observe(serial, dev_data):
                    # Coroutine, not the Future of an executor job: see the b1
                    # regression. The event is fired inside the task.
                    hass.async_create_task(_async_emit_alarm(serial, alarm_payload))
                consider_wake(serial)
            elif method == "getConfigFile":
                # Say once per device which exposed blocks it does not report,
                # so an "unavailable" target or alarm entity is explained.
                logged = state.setdefault("_config_blocks_logged", set())
                if serial not in logged:
                    logged.add(serial)
                    if missing := missing_blocks(config_file(state, serial)):
                        _LOGGER.debug("Mars Pro: %s reports no %s in its configuration",
                                      serial, ", ".join(missing))

    def on_mqtt_reconnect():
        """Called after successful MQTT reconnection — restore masterOn + poll."""
        for dev in devices:
            # Only the iHub Pro has the masterOn outlet. Never write to a device
            # we do not understand: a dimmer box answers getDevSta too, and
            # there is no reason to push it a command whose effect we cannot
            # predict. Reading stays unconditional.
            if dev["productType"] == DEVICE_IHUB10:
                if dev["serial"] in state.get("_master_off_by_user", ()):
                    # Switched off on purpose from Home Assistant: a reconnect
                    # must not undo that choice now that the command works.
                    _LOGGER.debug("Mars Pro: %s switched off by the user — not restoring",
                                  dev["serial"])
                    mqtt.publish(dev["serial"], dev["model"], "getDevSta",
                                 {"pid": dev["serial"]})
                    continue
                _LOGGER.info(
                    "Mars Pro MQTT reconnected — switching outlet 0 (master) on %s (the "
                    "only device that has that outlet)", dev["serial"]
                )
                mqtt.publish(dev["serial"], dev["model"], "setOutlet",
                             {"pid": dev["serial"], "num": MASTER_OUTLET, "on": 1})
            mqtt.publish(dev["serial"], dev["model"], "getDevSta",
                         {"pid": dev["serial"]})
        # Log per device, never a blanket message: an unconditional
        # "restoring masterOn" line once made a user believe we were writing to
        # a dimmer box we only ever poll.
        _LOGGER.debug("Mars Pro MQTT reconnected — %d device(s) polled (read-only)",
                      len(devices))

    mqtt = MarsProMQTT(
        hass,
        user=entry.data["mqtt_user"],
        password=entry.data["mqtt_pwd"],
        devices=devices,
        message_callback=on_mqtt_message,
        on_reconnect=on_mqtt_reconnect,
    )
    try:
        await mqtt.connect()
    except Exception as err:
        raise ConfigEntryNotReady(
            f"Cannot connect to the Mars Pro MQTT broker: {err}"
        ) from err
    state["mqtt"] = mqtt

    # Controllers keep their climate targets and alarm bands in the
    # configuration file. It is read on the same connection (read-only), at
    # startup and every CONFIG_POLL_SECONDS, so app-side changes show up too.
    controllers = [d for d in devices if d["productType"] in SUPPORTED_TYPES]

    def poll_config():
        state["_config_polled"] = time.monotonic()
        for dev in controllers:
            mqtt.publish(dev["serial"], dev["model"], "getConfigFile",
                         {"pid": dev["serial"]})

    # Poll after a short delay to let MQTT subscriptions settle
    def poll_devices():
        for dev in devices:
            mqtt.publish(dev["serial"], dev["model"], "getDevSta",
                         {"pid": dev["serial"]})
        poll_config()
    hass.loop.call_later(3, poll_devices)

    # Periodic health polling (every 60s)
    async def periodic_poll(now=None):
        for dev in devices:
            mqtt.publish(dev["serial"], dev["model"], "getDevSta",
                         {"pid": dev["serial"]})
        if time.monotonic() - state.get("_config_polled", 0) >= CONFIG_POLL_SECONDS:
            poll_config()
        state["_poll_timer"] = hass.loop.call_later(60,
            lambda: hass.async_create_task(periodic_poll()))

    state["_poll_timer"] = hass.loop.call_later(65,
        lambda: hass.async_create_task(periodic_poll()))

    async def async_generate_device_report(call: ServiceCall) -> None:
        """Probe devices and write a report the user can send us (manual trigger).

        Read-only: only getDevSta / getSysSta / getConfigFile are sent.
        """
        include_supported = call.data["include_supported"]
        test_writes = call.data["test_writes"]
        wait_seconds = call.data["wait_seconds"]

        targets = [
            d for d in devices
            if include_supported or d["productType"] not in SUPPORTED_TYPES
        ]
        if not targets:
            persistent_notification.async_create(
                hass,
                _text(hass, "nothing_to_report"),
                title="Mars Pro",
                notification_id=f"{DOMAIN}_report_result",
            )
            return

        _LOGGER.info(
            "Mars Pro: probing %d device(s) for the support report (read-only)",
            len(targets),
        )
        try:
            await _async_probe_and_write_report(hass, entry, targets, wait_seconds,
                                                test_writes)
        except Exception as err:  # noqa: BLE001
            _LOGGER.exception("Mars Pro: device report failed")
            await _async_notify(
                hass, "failed",
                names=_device_names(targets),
                error=f"{type(err).__name__}: {err}",
                service=f"{DOMAIN}.{SERVICE_GENERATE_REPORT}",
            )
            return

        await _async_notify(hass, "manual_ready", names=_device_names(targets),
                            link=_report_link(hass), issues=ISSUES_URL)

    async def async_fetch_alarm_feed(call: ServiceCall):
        """Return the cloud's server-side alarm log (read-only diagnostic).

        Answers the one question a device frame cannot: the *cause* of an alarm.
        Nothing is written, and no command is sent to any device — it only reads
        the account's own notification feed. Credentials come from the config
        entry, so a fresh login is made and discarded.
        """
        page = call.data["page"]
        api = MarsProAPI(entry.data["email"], entry.data["password"])
        try:
            await hass.async_add_executor_job(api.login)
            response = await hass.async_add_executor_job(api.fetch_alarm_feed, page)
        except Exception as err:  # noqa: BLE001 — the reply carries the failure
            _LOGGER.warning(
                "Mars Pro: alarm feed request failed (%s: %s)",
                type(err).__name__, err,
            )
            return {
                "ok": False,
                "error": f"{type(err).__name__}: {err}",
                "endpoint": ALARM_FEED_PATH,
                "page": page,
                "records": [],
            }
        result = parse_alarm_feed(response)
        result["endpoint"] = ALARM_FEED_PATH
        result["page"] = page
        # A read-only diagnostic is invisible at INFO level in a custom
        # integration, so the outcome is logged where it can actually be seen.
        _LOGGER.warning(
            "Mars Pro: alarm feed page %s — code=%s, %s record(s)",
            page, result.get("code"), result.get("count"),
        )
        return result

    if not hass.services.has_service(DOMAIN, SERVICE_FETCH_ALARM_FEED):
        hass.services.async_register(
            DOMAIN,
            SERVICE_FETCH_ALARM_FEED,
            async_fetch_alarm_feed,
            schema=SERVICE_FETCH_ALARM_FEED_SCHEMA,
            supports_response=SupportsResponse.ONLY,
        )

    _async_register_plan_actions(hass)

    if not hass.services.has_service(DOMAIN, SERVICE_GENERATE_REPORT):
        hass.services.async_register(
            DOMAIN,
            SERVICE_GENERATE_REPORT,
            async_generate_device_report,
            schema=SERVICE_GENERATE_REPORT_SCHEMA,
        )

    if not hass.data.get(f"{DOMAIN}_report_view_registered"):
        hass.http.register_view(MarsProReportView)
        hass.data[f"{DOMAIN}_report_view_registered"] = True

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = state
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Devices we cannot support yet: probe them on our own so the user has
    # nothing to install or run, and tell them where to send the result. This
    # runs as a background task: the probe waits ~12 s per device and must never
    # delay the integration setup.
    if unsupported:
        entry.async_create_background_task(
            hass,
            _async_auto_scan(hass, entry, unsupported),
            name=f"{DOMAIN}_auto_scan",
        )
    else:
        await _async_dismiss_unsupported_notification(hass)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    state = hass.data[DOMAIN].pop(entry.entry_id, {})
    if timer := state.get("_poll_timer"):
        timer.cancel()
    if timer := state.get("_wake_timer"):
        timer.cancel()
    if mqtt := state.get("mqtt"):
        mqtt.disconnect()
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _async_controller_for(hass: HomeAssistant, call: ServiceCall) -> tuple[dict, dict]:
    """(state, device) of the one controller an action is about; admins only.

    Looked up in the live state on every call: an action outlives a reload of
    the config entry, and the connection does not.
    """
    if call.context.user_id:
        user = await hass.auth.async_get_user(call.context.user_id)
        if user is None or not user.is_admin:
            raise Unauthorized(context=call.context)
    serial = call.data.get("serial")
    found = [
        (state, dev)
        for state in hass.data.get(DOMAIN, {}).values()
        for dev in state["devices"]
        if dev["productType"] in SUPPORTED_TYPES and serial in (None, dev["serial"])
    ]
    if len(found) != 1:
        raise ServiceValidationError(
            f"{len(found)} Mars Pro controllers match; set `serial` to pick exactly one."
        )
    return found[0]


def _async_register_plan_actions(hass: HomeAssistant) -> None:
    """Register marspro.get_plan and marspro.set_plan, once for all accounts."""

    async def answer(dev: dict, work) -> dict:
        """Run it. A refusal is returned, not raised: the REST API hides the
        text of a raised error, and the caller needs to know the reason."""
        who = {"serial": dev["serial"], "name": dev["name"]}
        try:
            return {"ok": True, **who, **await work}
        except PlanError as err:
            return {"ok": False, "error": err.code, "detail": str(err), **who}

    async def async_get_plan(call: ServiceCall) -> dict:
        state, dev = await _async_controller_for(hass, call)
        return await answer(dev, async_read_plan(state["mqtt"], dev["serial"], dev["model"]))

    async def async_set_plan(call: ServiceCall) -> dict:
        state, dev = await _async_controller_for(hass, call)
        if dev["productType"] not in PLAN_WRITABLE_TYPES:
            raise ServiceValidationError(
                f"Writing a plan has not been validated on {dev['productType']} yet."
            )
        result = await answer(dev, async_write_plan(
            state["mqtt"], dev["serial"], dev["model"], call.data["plan"],
            call.data.get("if_current"), call.data["dry_run"],
        ))
        if result["ok"] and not call.data["dry_run"] and not result["stored_as_sent"]:
            _LOGGER.warning(
                "Mars Pro: %s did not confirm the new growth plan (ack code=%s, read back=%s)",
                dev["serial"], result["ack_code"], result["read_back"],
            )
        return result

    for name, handler, schema in (
        (SERVICE_GET_PLAN, async_get_plan, SERVICE_GET_PLAN_SCHEMA),
        (SERVICE_SET_PLAN, async_set_plan, SERVICE_SET_PLAN_SCHEMA),
    ):
        if not hass.services.has_service(DOMAIN, name):
            hass.services.async_register(
                DOMAIN, name, handler, schema=schema,
                supports_response=SupportsResponse.ONLY,
            )


async def _async_auto_scan(hass: HomeAssistant, entry: ConfigEntry,
                           targets: list[dict]) -> None:
    """Probe the unsupported devices automatically, then point the user to the report.

    Only genuinely unknown types reach this function: types listed in
    KNOWN_NO_ENTITY_TYPES are no longer probed on startup (see
    `async_setup_entry`), because opening a second broker connection for a
    device that already works in the vendor app is not a risk worth taking.
    """
    names = _device_names(targets)
    _LOGGER.info(
        "Mars Pro: automatically probing %d unsupported device(s) (read-only)",
        len(targets),
    )
    try:
        await _async_probe_and_write_report(
            hass, entry, targets, AUTO_SCAN_WAIT_SECONDS
        )
        link = _report_link(hass)
    except Exception as err:  # noqa: BLE001
        _LOGGER.exception("Mars Pro: automatic device report failed")
        await _async_notify(
            hass, "failed", names=names, error=f"{type(err).__name__}: {err}",
            service=f"{DOMAIN}.{SERVICE_GENERATE_REPORT}",
        )
        return

    await _async_notify(hass, "ready", names=names, link=link, issues=ISSUES_URL)


async def _async_probe_and_write_report(hass: HomeAssistant, entry: ConfigEntry,
                                        targets: list[dict], wait_seconds: int,
                                        test_writes: bool = False) -> str:
    """Probe the given devices and write the report. Returns its path.

    Read-only unless `test_writes` is set: the write probe only rewrites the
    values the device itself just reported, so nothing changes state.
    """
    # Refresh the account's device list so the cloud metadata in the report
    # (connectStatus, deviceInfo, …) describes *now*, not the moment Home
    # Assistant started. A report generated days after a restart would
    # otherwise carry stale values — and connectStatus is exactly what tells us
    # whether a device is reachable at all.
    try:
        api = MarsProAPI(entry.data["email"], entry.data["password"])
        await hass.async_add_executor_job(api.login)
        fresh = {d["serial"]: d for d in
                 await hass.async_add_executor_job(api.fetch_devices)}
        targets = [{**d, **fresh.get(d["serial"], {})} for d in targets]
    except Exception as err:  # noqa: BLE001 - the report must still be written
        _LOGGER.warning(
            "Mars Pro: could not refresh the device list (%s: %s) — the report "
            "will use the values read at startup", type(err).__name__, err
        )

    probes: dict[str, dict] = {}
    for device in targets:
        probes[device["serial"]] = await hass.async_add_executor_job(
            probe_device,
            MQTT_HOST,
            entry.data["mqtt_user"],
            entry.data["mqtt_pwd"],
            device,
            wait_seconds,
            test_writes,
        )

    integration = await async_get_integration(hass, DOMAIN)
    report = build_report(
        targets,
        probes,
        SUPPORTED_TYPES,
        integration.version or "unknown",
        MQTT_HOST,
        ha_version=HA_VERSION,
        generated_at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
    )

    path = hass.config.path(REPORT_FILENAME)
    await hass.async_add_executor_job(_write_report, path, report)
    _LOGGER.warning("Mars Pro: device support report written to %s", path)
    return path


def _report_link(hass: HomeAssistant) -> str:
    """Return a signed, expiring **absolute** URL serving the report.

    The URL must be absolute: the phone apps hand a bare relative path over to
    an external browser, where it cannot be resolved and the link looks dead.
    """
    path = async_sign_path(hass, MarsProReportView.url, REPORT_LINK_TTL)
    try:
        base = get_url(
            hass, allow_internal=True, allow_external=True, allow_cloud=True
        )
    except NoURLAvailableError:
        # last resort: relative link, still fine when opened from the web UI
        return path
    return f"{base}{path}"


def _device_names(devices: list[dict]) -> str:
    return ", ".join(f"{d['name']} ({d['productType']})" for d in devices)


def _messages(hass: HomeAssistant) -> dict:
    """Notification texts for the user's language."""
    language = str(getattr(hass.config, "language", "en") or "en")[:2]
    return MESSAGES.get(language, MESSAGES["en"])


def _text(hass: HomeAssistant, key: str, **kwargs) -> str:
    """Translated notification body, formatted with the given values."""
    texts = _messages(hass)
    template = texts.get(key) or MESSAGES["en"].get(key, "")
    try:
        return template.format(**kwargs)
    except (KeyError, IndexError):  # never fail on a text formatting issue
        return template


async def _async_notify(hass: HomeAssistant, key: str, **kwargs) -> None:
    """Create (or replace) the notification, in the user's language."""
    persistent_notification.async_create(
        hass,
        _text(hass, key, **kwargs),
        title=_messages(hass).get("title", "Mars Pro"),
        notification_id=UNSUPPORTED_NOTIFICATION_ID,
    )


async def _async_dismiss_unsupported_notification(hass: HomeAssistant) -> None:
    """Remove the notification once every device is supported."""
    try:
        persistent_notification.async_dismiss(hass, UNSUPPORTED_NOTIFICATION_ID)
    except Exception:  # noqa: BLE001 - cosmetic only
        pass


def _read_report(path: str) -> str:
    """Read the report from disk (runs in an executor)."""
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def _write_report(path: str, report: str) -> None:
    """Write the report to disk (runs in an executor)."""
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(report)
