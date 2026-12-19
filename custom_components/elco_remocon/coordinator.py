"""DataUpdateCoordinator for Elco Remocon-Net."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

try:
    from homeassistant.helpers.storage import Store
except ImportError:  # standalone unit tests stub homeassistant without helpers.storage
    Store = None  # type: ignore[assignment]

from .api import RemoconAuthError, RemoconClient, RemoconConnectionError, RemoconData
from .const import (
    CONF_GATEWAY_ID,
    CONF_SCAN_INTERVAL,
    CONF_ZONE,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)


def make_lifetime_store(hass: HomeAssistant, entry_id: str) -> Any:
    """Versioned Store holding the persisted lifetime max/rollover state."""
    return Store(hass, 1, f"{DOMAIN}.{entry_id}.lifetime")


class ElcoRemoconCoordinator(DataUpdateCoordinator[RemoconData]):
    """Coordinator to poll Elco Remocon-Net data."""

    # Weekly time programs change rarely; poll them on a slow cadence and
    # carry the last good read over between polls.
    SCHEDULE_POLL_EVERY = 5

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
    ) -> None:
        scan_interval = int(
            config_entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        )
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            config_entry=config_entry,
            update_interval=timedelta(seconds=scan_interval),
            always_update=False,
        )
        self.client = RemoconClient(
            email=config_entry.data[CONF_EMAIL],
            password=config_entry.data[CONF_PASSWORD],
            gateway_id=config_entry.data[CONF_GATEWAY_ID],
            zone=config_entry.data.get(CONF_ZONE, "1"),
        )
        self._poll_count = 0
        self._lifetime_store = make_lifetime_store(hass, config_entry.entry_id)
        self._stored_lifetime: dict[str, Any] | None = None

    async def async_load_persisted_lifetime(self) -> None:
        """Load the persisted lifetime state and seed the client clamp.

        Called before the first refresh so that, after an HA restart, the
        reconstructed *_lifetime counters still clamp against the disk-backed
        max and a gateway day/month-list (p=3/p=4) rollover is detected
        against the stored lists instead of publishing a decrease.
        """
        data = await self._lifetime_store.async_load()
        if data:
            self._stored_lifetime = data
            self.client.set_persisted_lifetime(data)

    async def async_persist_lifetime(self) -> None:
        """Merge the current lifetime values into the persisted store.

        Stored shape v1: {"ch"/"dhw": {"max", "p3", "p4", "base"}, "total":
        {"max", "base"}}. Maxima merge with max() against the stored values;
        the p3 day-list copy, the p4 month-list copy and the rollover base
        offset are written together with the max in one debounced save so a
        restart between rollover and save cannot reintroduce the drop.
        """
        current = self.client.last_lifetime_energy
        rollover = self.client.lifetime_rollover
        stored = self._stored_lifetime or {}
        merged: dict[str, Any] = {}
        for key, value in zip(("ch", "dhw", "total"), current):
            if value is None:
                if key in stored:
                    merged[key] = stored[key]
                continue
            entry: dict[str, Any] = dict(stored.get(key) or {})
            entry["max"] = max(float(value), float(entry.get("max") or 0.0))
            merged[key] = entry
        for key in ("ch", "dhw"):
            if key not in merged:
                continue
            state = rollover.get(key) or {}
            if state.get("p3"):
                merged[key]["p3"] = list(state["p3"])
            if state.get("p4"):
                merged[key]["p4"] = list(state["p4"])
            if state.get("base"):
                merged[key]["base"] = state["base"]
        if merged.get("ch") and merged.get("dhw") and "total" in merged:
            merged["total"]["base"] = round(
                (merged["ch"].get("base") or 0.0) + (merged["dhw"].get("base") or 0.0), 4
            )
        if merged != stored:
            self._stored_lifetime = merged
            # HA's Store.async_delay_save expects a callable evaluated at write
            # time; passing the dict itself would raise TypeError on the delayed
            # write and silently persist nothing.
            self._lifetime_store.async_delay_save(lambda: merged)

    async def _async_update_data(self) -> RemoconData:
        """Fetch data from the Remocon-Net cloud API."""
        try:
            data = await self.hass.async_add_executor_job(self.client.get_data)
            try:
                await self.async_persist_lifetime()
            except Exception as err:  # noqa: BLE001 - storage must never fail the poll
                _LOGGER.warning("Could not persist EM20 lifetime state: %s", err)
            if self.client.is_flat_api:
                self._poll_count += 1
                if self._poll_count % self.SCHEDULE_POLL_EVERY == 1:
                    data.time_progs = await self.hass.async_add_executor_job(
                        self.client.get_time_progs
                    )
                else:
                    data.time_progs = dict(self.client._last_time_progs)
            return data
        except RemoconAuthError as err:
            raise ConfigEntryAuthFailed("Authentication failed") from err
        except RemoconConnectionError as err:
            raise UpdateFailed(f"Connection error: {err}") from err
        except Exception as err:
            raise UpdateFailed(f"Error fetching data: {err}") from err
