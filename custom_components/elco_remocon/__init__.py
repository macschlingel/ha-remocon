"""Elco Remocon-Net integration for Home Assistant."""

from __future__ import annotations

import logging

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import config_validation as cv

from .api import (
    TIME_PROG_DHW_ID,
    TIME_PROG_HEATING_IDS,
    RemoconClient,
    RemoconDataError,
)
from .const import CONF_GATEWAY_ID, CONF_ZONE, DOMAIN
from .coordinator import ElcoRemoconCoordinator, make_lifetime_store

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.CLIMATE,
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.WATER_HEATER,
    Platform.SWITCH,
    Platform.TIME,
]

# program name -> progId (writable programs only; buffer progIds 4-6 are
# rejected by SetTimeProg and stay read-only via the schedule sensors)
SERVICE_PROGRAMS: dict[str, int] = {
    "heating_z1": TIME_PROG_HEATING_IDS[0],
    "heating_z2": TIME_PROG_HEATING_IDS[1],
    "heating_z3": TIME_PROG_HEATING_IDS[2],
    "dhw": TIME_PROG_DHW_ID,
}

_DAYS = ("sunday", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday")

SET_TIME_PROGRAM_SCHEMA = vol.Schema({
    vol.Required("program"): vol.In(SERVICE_PROGRAMS),
    vol.Optional("gateway_id"): cv.string,
    vol.Optional("day"): vol.In(_DAYS),
    vol.Optional("comfort_start"): cv.time,
    vol.Optional("comfort_end"): cv.time,
    vol.Optional("blocks"): vol.All(
        cv.ensure_list,
        [vol.All([cv.time, cv.time], vol.Length(min=2, max=2))],
        vol.Length(min=1, max=3),
    ),
})


def _resolve_coordinator(hass: HomeAssistant, gateway_id: str | None) -> ElcoRemoconCoordinator:
    """Pick the coordinator a set_time_program call targets.

    The service is registered only once for the whole domain, so with several
    config entries (multiple gateways) the target must be selected at call
    time via gateway_id; with a single entry it is used implicitly.
    """
    coordinators: dict[str, ElcoRemoconCoordinator] = hass.data.get(DOMAIN, {})
    if gateway_id is not None:
        for entry_id, candidate in coordinators.items():
            entry = hass.config_entries.async_get_entry(entry_id)
            if entry is not None and entry.data.get(CONF_GATEWAY_ID) == gateway_id:
                return candidate
        raise ValueError(f"No elco_remocon config entry for gateway_id {gateway_id!r}")
    if len(coordinators) == 1:
        return next(iter(coordinators.values()))
    if not coordinators:
        raise ValueError("No elco_remocon config entry is set up")
    raise ValueError(
        "Multiple elco_remocon config entries are set up; "
        "pass gateway_id to select the target gateway"
    )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Elco Remocon-Net from a config entry."""
    coordinator = ElcoRemoconCoordinator(hass, entry)
    # Disk state must load before the first refresh so the lifetime clamp is
    # seeded from the persisted max (restart protection).
    load_persisted = getattr(coordinator, "async_load_persisted_lifetime", None)
    if load_persisted is not None:
        await load_persisted()
    await coordinator.async_config_entry_first_refresh()

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Apply scan-interval changes from the options flow without a restart.
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    async def handle_set_time_program(call: ServiceCall) -> None:
        """Set a time program: single block (comfort_start/end), optionally
        for one day only, or multiple blocks applied to the whole week."""
        coordinator = _resolve_coordinator(hass, call.data.get("gateway_id"))
        prog_id = SERVICE_PROGRAMS[call.data["program"]]
        day_name = call.data.get("day")
        day = _DAYS.index(day_name) if day_name else None
        blocks_field = call.data.get("blocks")

        if blocks_field:
            if day is not None:
                raise ValueError("day is not supported together with multiple blocks")
            blocks = [
                (b[0].strftime("%H:%M"), b[1].strftime("%H:%M")) for b in blocks_field
            ]

            def _write() -> None:
                coordinator.client.set_time_prog_week(prog_id, blocks)
        else:
            start = call.data.get("comfort_start")
            end = call.data.get("comfort_end")
            if start is None or end is None:
                raise ValueError("Provide comfort_start/comfort_end or blocks")
            hhmm = (start.strftime("%H:%M"), end.strftime("%H:%M"))

            def _write() -> None:
                if day is not None:
                    coordinator.client.set_time_prog_slice(prog_id, day, *hhmm)
                else:
                    coordinator.client.set_time_prog_week(prog_id, [hhmm])

        try:
            await hass.async_add_executor_job(_write)
        except RemoconDataError as err:
            raise ValueError(str(err)) from err
        await coordinator.async_request_refresh()

    # Service registration is domain-global: register only once, the handler
    # resolves the target config entry per call via gateway_id.
    if not hass.services.has_service(DOMAIN, "set_time_program"):
        hass.services.async_register(
            DOMAIN, "set_time_program", handle_set_time_program,
            schema=SET_TIME_PROGRAM_SCHEMA,
        )

    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the entry when options change (e.g. scan interval)."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id)
        if not hass.data[DOMAIN]:
            hass.services.async_remove(DOMAIN, "set_time_program")
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove the persisted lifetime state when the config entry is removed."""
    await make_lifetime_store(hass, entry.entry_id).async_remove()
