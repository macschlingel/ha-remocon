"""API client for the Elco Remocon-Net cloud service."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from functools import wraps
from math import isfinite
from threading import Lock
from typing import Any, Callable, Literal, Optional
from urllib.parse import quote
from weakref import WeakValueDictionary

import requests

from .const import (
    MODE_AUTOMATIC,
    MODE_COMFORT,
    MODE_PROTECTION,
    MODE_REDUCTION,
)

_LOGGER = logging.getLogger(__name__)

_SCHEDULE_LOCKS_GUARD = Lock()
_SCHEDULE_WRITE_LOCKS: WeakValueDictionary[tuple[str, int], Lock] = (
    WeakValueDictionary()
)


def _serialize_schedule_write(method: Callable[..., Any]) -> Callable[..., Any]:
    """Serialize complete weekly-program read/modify/write cycles per gateway."""
    @wraps(method)
    def wrapped(self, prog_id: int, *args, **kwargs):
        key = (str(self._gateway_id).casefold(), int(prog_id))
        with _SCHEDULE_LOCKS_GUARD:
            lock = _SCHEDULE_WRITE_LOCKS.get(key)
            if lock is None:
                lock = Lock()
                _SCHEDULE_WRITE_LOCKS[key] = lock
        with lock:
            return method(self, prog_id, *args, **kwargs)

    return wrapped

BASE_URL = "https://www.remocon-net.remotethermo.com"

# Seconds; connections and existing requests keep the default timeout.
DEFAULT_REQUEST_TIMEOUT = 15
BSB_BROWSER_READ_TIMEOUT = 30
SLOW_REQUEST_THRESHOLD = 10

FEATURES_PAYLOAD = {
    "zones": [{"num": 1, "name": "", "roomSens": False, "geofenceDeroga": False,
               "virtInfo": None, "isHidden": False}],
    "solar": False, "convBoiler": False, "commBoiler": False, "hpSys": False,
    "hybridSys": False, "cascadeSys": False, "dhwProgSupported": True,
    "virtualZones": False, "hasVmc": False, "extendedTimeProg": False,
    "hasBoiler": True, "pilotSupported": False, "isVmcR2": False,
    "isEvo2": False, "dhwHidden": False, "dhwBoilerPresent": True,
    "dhwModeChangeable": True, "hvInputOff": False, "autoThermoReg": False,
    "hasMetering": False, "hasFireplace": False, "hasSlp": False,
    "hasEm20": False, "hasEm30": False, "systemServices": 0,
    "hasTwoCoolingTemp": False, "bmsActive": False, "hpCascadeSys": False,
    "hpCascadeConfig": -1, "bufferTimeProgAvailable": False,
    "distinctHeatCoolSetpoints": False, "hasZoneNames": False,
    "zoneManagerStandAlone": False, "hydraulicScheme": None,
    "preHeatingSupported": False, "hasGahp": False, "zigbeeActive": False,
    "hasSlpAloneOnBus": False, "isSlpCascade": False,
    "hasZeroColdWaterProg": False, "weatherProvider": 0,
    "hasDhwTimeProgTemperatures": 2, "isGSWHCommercialAloneOnBus": False,
}

# Feature profile observed for Aerotop Split gateways. Used only by the flat
# R2 fallback, whose response depends on the installation feature description.
FLAT_FEATURES_PAYLOAD = {
    **FEATURES_PAYLOAD,
    "solar": False, "convBoiler": False, "commBoiler": False, "hpSys": True,
    "hybridSys": False, "cascadeSys": False, "dhwProgSupported": True,
    "virtualZones": False, "hasVmc": False, "extendedTimeProg": False,
    "hasBoiler": False, "pilotSupported": True, "isVmcR2": False,
    "isEvo2": False, "dhwHidden": False, "dhwBoilerPresent": True,
    "dhwModeChangeable": True, "hvInputOff": False, "autoThermoReg": True,
    "hasMetering": True, "hasFireplace": False, "hasSlp": False,
    "hasEm20": True, "hasEm30": False, "systemServices": None,
    "hasTwoCoolingTemp": True, "bmsActive": False, "hpCascadeSys": False,
    "hpCascadeSysPcm5": False, "hpCascadeConfig": -1,
    "bufferTimeProgAvailable": True, "distinctHeatCoolSetpoints": True,
    "hasZoneNames": True, "hydraulicScheme": 5, "preHeatingSupported": False,
    "hasGahp": False, "zigbeeActive": False, "hasSlpAloneOnBus": False,
    "isSlpCascade": False, "hasZeroColdWaterProg": False,
    "weatherProvider": 1, "hasDhwTimeProgTemperatures": 1,
    "isGSWHCommercialAloneOnBus": False,
}

FLAT_RELEVANT_ITEM_IDS = {
    "ZoneComfortTemp", "ZoneEconomyTemp", "ZoneDesiredTemp", "ZoneMeasuredTemp",
    "ZoneMode", "ZoneHeatRequest", "OutsideTemp", "DhwStorageTemperature",
    "DhwTimeProgComfortTemp", "DhwTimeProgEconomyTemp", "DhwMode",
    "IsHeatingPumpOn", "HeatingCircuitPressure",    "ChFlowSetpointTemp",
    "IsDhwBoost", "IsQuite", "PlantMode",
    # Diagnostics (Phase 2 of the nightly-peaks plan). Live-verified on the
    # Aerotop MONO 15.2 ODU (GALEVO) gateway 2026-11-05. NOTE: measured flow is
    # HeatingFlowTemp (NOT ChFlowTemp, which this gateway omits); menuItem 349
    # is a broken sentinel here. No instantaneous power / compressor-frequency
    # dataItem exists on this gateway - use Shelly 3EM / SHM2 for power.
    "HeatingFlowTemp", "HeatingFlowOffset", "IsResistorOn", "DefrostActive",
    "DhwHeatRequest",
}

# menuItems (numbered controller parameters, GET /api/v2/menuItems/{gw}).
# ONE unsupported number fails the whole batch with HTTP 500, so each ID is
# requested on its own and failures are isolated. Live-verified on the
# Aerotop MONO 15.2 ODU (GALEVO) gateway 2026-11-05; IDs that return EMPTY or
# 500 on a given plant are simply absent from the result.
# NOTE: menuItem 349 ("CH flow temperature") returns a raw sentinel (3276.0)
# on this gateway, NOT a temperature - do not use it. Measured flow comes from
# the HeatingFlowTemp dataItem / menuItem 348 instead.
FLAT_MENU_ITEM_IDS = (119, 130, 146, 302, 303, 304, 305, 339, 340, 341, 348, 391)

# EM20 consumption report: GET /api/v2/remote/reports/{gw}/consSequencesApi8
# Returns [{"k": type, "p": period, "v": [kWh buckets]}]. k=1 CH electricity,
# k=2 DHW electricity, k=3 cooling. p=1 -> 24 x 2h buckets (last 48 h),
# p=2 -> last 7 days, p=3 -> previous-month days + current-month days to date,
# p=4 -> completed months (last entry = previous month).
CONSUMPTION_REPORT_PATH = "/api/v2/remote/reports/{gw}/consSequencesApi8?usages=Ch%2CDhw%2CCooling"
CONSUMPTION_KIND_CH = 1
CONSUMPTION_KIND_DHW = 2
CONSUMPTION_PERIOD_BUCKETS = 1
CONSUMPTION_PERIOD_DAYS = 2
CONSUMPTION_PERIOD_MONTH_DAYS = 3
CONSUMPTION_PERIOD_MONTHS = 4

# Seconds between EM20 consumption-report polls (the cloud updates the 2-hour
# buckets at even hours; polling faster is pointless).
METERING_POLL_INTERVAL = 900


def _persisted_max(entry: Any) -> Optional[float]:
    """Max value of one persisted lifetime store entry ({"max": ...}); None if absent."""
    if isinstance(entry, dict) and entry.get("max") is not None:
        return float(entry["max"])
    return None

DHW_WRITE_REQUIRED_ITEM_IDS = (
    "DhwTimeProgComfortTemp",
    "DhwTimeProgEconomyTemp",
    "DhwMode",
    "DhwStorageTemperature",
)
DHW_WRITE_OPTIONAL_ITEM_IDS = (
    "IsDhwBoost",
)
DHW_WRITE_ITEM_IDS = DHW_WRITE_REQUIRED_ITEM_IDS + DHW_WRITE_OPTIONAL_ITEM_IDS

# Weekly time programs (R2 PlantTimeProg). progId map live-probed on GALEVO
# gateways: 1-3 = heating zones, 7 = DHW; 4-6 are buffer candidates and are
# only used when they return a real (non-placeholder) plan.
TIME_PROG_HEATING_IDS = (1, 2, 3)
TIME_PROG_DHW_ID = 7
TIME_PROG_BUFFER_CANDIDATE_IDS = (4, 5, 6)
TIME_PROG_WRITABLE_IDS = frozenset({*TIME_PROG_HEATING_IDS, TIME_PROG_DHW_ID})
SCHEDULE_MAX_BLOCKS = 3

# AJAX headers the R2 web app sends with every postJson/getJson call.
AJAX_HEADERS = {
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Ajax-Request": "json",
    "X-Requested-With": "XMLHttpRequest",
}

# Advanced-settings group written together when toggling quiet mode.
QUIET_MODE_ITEM_IDS = ("IsQuite", "QuietModeStart", "QuietModeEnd")

_PlantHomeVariant = Literal["planthome_si", "bsb_si", "bsb_browser"]


def _optional_bool(value: Any) -> bool | None:
    """Parse a reported state without treating missing data as off."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    elif isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    return None


def _optional_temperature(value: Any) -> float | None:
    """Parse an optional setpoint without inventing a zero temperature."""
    if isinstance(value, bool):
        return None
    try:
        temperature = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return temperature if isfinite(temperature) else None


def _as_dict(value: Any) -> dict[str, Any]:
    """Return value if it is a dict, else an empty dict.

    The gateway is inconsistent about list entry types in PlantTimeProg
    responses (days/slices entries are dicts in some plans, plain ints in
    others); never call .get on a non-dict.
    """
    return value if isinstance(value, dict) else {}


def _int_or(value: Any, default: int) -> int:
    """int(value) when parseable, else default — 0 is a valid value."""
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def iter_plan_days(plan: Any):
    """Yield (day_num, slices) for one weeklyPlan entry, tolerating both
    shapes the gateway uses: ``{"days": [{"day": N, "slices": [...]}]}`` and
    the flat ``{"days": [N, ...], "slices": [...]}`` (plan-level slices)."""
    plan_d = _as_dict(plan)
    days = plan_d.get("days") or []
    plan_slices = plan_d.get("slices")
    for entry in days:
        if isinstance(entry, dict):
            day_num = _int_or(entry.get("day"), -1)
            slices = entry.get("slices")
            if slices is None:
                slices = plan_slices
            yield day_num, slices if isinstance(slices, list) else []
        else:
            day_num = _int_or(entry, -1)
            yield day_num, plan_slices if isinstance(plan_slices, list) else []


class RemoconApiError(Exception):
    """Base exception for API errors."""


class RemoconAuthError(RemoconApiError):
    """Authentication failed."""


class RemoconConnectionError(RemoconApiError):
    """Connection error."""


class RemoconDataError(RemoconApiError):
    """Data error."""


@dataclass
class RemoconData:
    """All data from the heating system."""

    # Zone
    comfort_temp: float = 0.0
    comfort_temp_min: float = 5.0
    comfort_temp_max: float = 35.0
    comfort_temp_step: float = 0.5
    reduced_temp: float = 0.0
    desired_temp: float = 0.0
    room_temp: float = 0.0
    zone_mode: int = MODE_AUTOMATIC
    zone_mode_texts: list[str] = field(default_factory=list)
    heating_active: bool | None = False
    cooling_active: bool | None = False
    heat_or_cool_request: bool | None = None
    # Plant
    outside_temp: float = 0.0
    dhw_temp: float = 0.0
    dhw_comfort_temp: float | None = None
    dhw_reduced_temp: float | None = None
    dhw_mode: int = 0
    dhw_enabled: bool = False
    dhw_available: bool = False
    dhw_boost: bool = False
    dhw_boost_available: bool = False
    dhw_comfort_temp_min: float = 35.0
    dhw_comfort_temp_max: float = 65.0
    dhw_comfort_temp_step: float = 1.0
    dhw_reduced_temp_min: float = 30.0
    dhw_reduced_temp_max: float = 55.0
    dhw_reduced_temp_step: float = 1.0
    dhw_mode_text: str = ""
    plant_mode: int = -1
    plant_mode_text: str = ""
    quiet_mode: bool = False
    zone_mode_text: str = ""
    heat_pump_on: bool | None = False
    flame_sensor: bool | None = None
    # System (from v2 API)
    system_pressure: Optional[float] = None
    flow_temperature: Optional[float] = None
    # Diagnostics (flat R2 gateways; None when the gateway omits the item).
    # NOTE: on flat R2, `flow_temperature` is the MEASURED flow temperature
    # (`HeatingFlowTemp`; live-verified on Aerotop MONO 15.2 ODU 2026-11-05 —
    # this gateway omits ChFlowTemp and menuItem 349 returns a raw sentinel).
    # The setpoint is `flow_setpoint_temperature` (`ChFlowSetpointTemp`,
    # menuItem 391 as fallback). The existing `flow_temp` entity unique ID is
    # kept, but its semantics changed from setpoint to measured on flat R2.
    flow_setpoint_temperature: Optional[float] = None
    return_temperature: Optional[float] = None
    power_w: Optional[float] = None
    compressor_freq_hz: Optional[float] = None
    compressor_modulation: Optional[float] = None
    hp_water_temperature: Optional[float] = None
    hp_outside_temp: Optional[float] = None
    hp_mode: Optional[int] = None
    backup_heater_on: Optional[bool] = None
    dhw_heating_rod_on: Optional[bool] = None
    defrost_active: Optional[bool] = None
    dhw_request: Optional[bool] = None
    heating_curve_offset: Optional[float] = None
    # EM20 metering (slower, separate fetch; None when unavailable).
    energy_consumed_ch_kwh: Optional[float] = None
    energy_consumed_dhw_kwh: Optional[float] = None
    energy_consumed_total_kwh: Optional[float] = None
    # EM20 lifetime counters reconstructed from the day/month sequences
    # (monotonic, clamped against gateway resets; None when unavailable).
    energy_consumed_ch_lifetime_kwh: Optional[float] = None
    energy_consumed_dhw_lifetime_kwh: Optional[float] = None
    energy_consumed_total_lifetime_kwh: Optional[float] = None
    # Meta
    has_room_sensor: bool = False
    # Weekly time programs keyed by progId (flat-R2 gateways only)
    time_progs: dict[int, Any] = field(default_factory=dict)


class RemoconClient:
    """Synchronous API client for Elco Remocon-Net."""

    def __init__(
        self,
        email: str,
        password: str,
        gateway_id: str,
        zone: str = "1",
        persisted_lifetime: dict[str, Any] | None = None,
    ) -> None:
        self._email = email
        self._password = password
        self._gateway_id = gateway_id
        self._zone = zone
        self._session: Optional[requests.Session] = None
        self._planthome_variant: _PlantHomeVariant | None = None
        self._flat_api = False
        self._last_logged_variant: _PlantHomeVariant | Literal["flat"] | None = None
        self._last_time_progs: dict[int, Any] = {}
        # Negative so the very first poll always fetches metering: right after a
        # host/HAOS reboot time.monotonic() can still be below
        # METERING_POLL_INTERVAL, and skipping the fetch on the first refresh
        # would leave the energy sensors without data at entity setup.
        self._last_metering_fetch: float = -METERING_POLL_INTERVAL
        # Last successfully fetched EM20 kWh (ch, dhw, total); carried over
        # between the rate-limited metering polls so the sensors don't flap to
        # "unknown" every poll.
        self._last_energy: tuple[Optional[float], Optional[float], Optional[float]] = (
            None, None, None,
        )
        # Last successfully derived EM20 lifetime kWh (ch, dhw, total); carried
        # over between the rate-limited metering polls and used to clamp the
        # reconstructed counter against gateway resets (TOTAL_INCREASING).
        self._last_lifetime_energy: tuple[Optional[float], Optional[float], Optional[float]] = (
            None, None, None,
        )
        # Per-kind day/month-list rollover bookkeeping {"ch"/"dhw": {"p3": [...],
        # "p4": [...], "base": kWh offset}}; seeded from the persisted store on
        # HA restart.
        self._lifetime_rollover: dict[str, dict[str, Any]] = {}
        if persisted_lifetime is not None:
            self.set_persisted_lifetime(persisted_lifetime)

    def set_persisted_lifetime(self, persisted: dict[str, Any]) -> None:
        """Seed the lifetime clamp and rollover state from the persisted store.

        `persisted` is the v1 store shape {"ch"/"dhw": {"max", "p3", "p4",
        "base"}, "total": {"max", "base"}}; missing keys seed as None/empty
        (stores written before the p3 day list was tracked simply start
        tracking it from the next poll, base unchanged).
        """
        self._last_lifetime_energy = (
            _persisted_max(persisted.get("ch")),
            _persisted_max(persisted.get("dhw")),
            _persisted_max(persisted.get("total")),
        )
        self._lifetime_rollover = {}
        for key in ("ch", "dhw"):
            entry = persisted.get(key)
            if not isinstance(entry, dict):
                continue
            self._lifetime_rollover[key] = {
                "p3": [float(v) for v in entry.get("p3") or []],
                "p4": [float(v) for v in entry.get("p4") or []],
                "base": float(entry.get("base") or 0.0),
            }

    @property
    def last_lifetime_energy(self) -> tuple[Optional[float], Optional[float], Optional[float]]:
        """Last published lifetime kWh (ch, dhw, total); the disk-backed clamp seed."""
        return self._last_lifetime_energy

    @property
    def lifetime_rollover(self) -> dict[str, dict[str, Any]]:
        """Per-kind rollover state (last p3 day list, p4 month list + base offset)."""
        return self._lifetime_rollover

    @property
    def is_flat_api(self) -> bool:
        """Whether this gateway uses the flat R2 data format."""
        return self._flat_api

    def login(self) -> None:
        """Authenticate and store session cookie."""
        s = requests.Session()
        url = f"{BASE_URL}/R2/Account/Login?returnUrl=HTTP/2"
        payload = (
            f"Email={quote(self._email, safe='')}"
            f"&Password={quote(self._password, safe='')}"
            f"&RememberMe=false"
        )
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "Cookie": "browserUtcOffset=-120",
        }
        try:
            resp = s.post(url, headers=headers, data=payload, timeout=DEFAULT_REQUEST_TIMEOUT)
        except requests.RequestException as err:
            raise RemoconConnectionError(str(err)) from err

        if resp.status_code in (401, 403):
            raise RemoconAuthError("Invalid credentials")
        resp.raise_for_status()

        try:
            data = resp.json()
        except ValueError as err:
            raise RemoconAuthError("Could not parse login response") from err

        if not data.get("ok"):
            raise RemoconAuthError(data.get("message", "Login failed"))

        self._session = s

    def _get_session(self) -> requests.Session:
        if self._session is None:
            self.login()
        return self._session  # type: ignore[return-value]

    def _request(
        self,
        method: str,
        path: str,
        *,
        api_variant: _PlantHomeVariant | Literal["flat"] | None = None,
        **kwargs: Any,
    ) -> Any:
        s = self._get_session()
        url = f"{BASE_URL}{path}"
        timeout = (
            (DEFAULT_REQUEST_TIMEOUT, BSB_BROWSER_READ_TIMEOUT)
            if api_variant == "bsb_browser"
            else DEFAULT_REQUEST_TIMEOUT
        )
        kwargs.setdefault("timeout", timeout)
        started = time.monotonic() if api_variant is not None else None
        outcome = "failed"
        try:
            try:
                resp = s.request(method, url, **kwargs)
                if resp.status_code in (401, 403):
                    raise RemoconAuthError("Session expired")
                resp.raise_for_status()
            except requests.RequestException as err:
                if isinstance(err, requests.Timeout):
                    outcome = "timed out"
                err_msg = str(err)
                if getattr(err, "response", None) is not None:
                    err_msg += f" - Response: {err.response.text}"
                _LOGGER.error("API Request failed: %s", err_msg)
                raise RemoconConnectionError(err_msg) from err

            try:
                data = resp.json()
            except ValueError as err:
                _LOGGER.error("Invalid JSON response from API: %s", resp.text)
                raise RemoconDataError("Could not parse API response") from err
            outcome = (
                "failed"
                if isinstance(data, dict) and not data.get("ok", True)
                else "completed"
            )
            return data
        finally:
            if api_variant is not None and started is not None:
                self._log_request_duration(api_variant, time.monotonic() - started, outcome)

    def _log_request_duration(
        self, variant: _PlantHomeVariant | Literal["flat"], duration: float, outcome: str
    ) -> None:
        """Report only the variant, outcome and elapsed request time."""
        if outcome == "timed out":
            _LOGGER.info("REMOCON API %s: request timed out after %.1fs", variant, duration)
            return
        slow = duration >= SLOW_REQUEST_THRESHOLD
        log = _LOGGER.info if slow else _LOGGER.debug
        log(
            "REMOCON API %s: %s %s in %.1fs",
            variant, "slow request" if slow else "request", outcome, duration,
        )

    def _request_planthome_variant(self, variant: _PlantHomeVariant) -> Any:
        """Read one endpoint using its matching query and request body."""
        prefix = "/R2/PlantHome" if variant == "planthome_si" else "/R2/PlantHomeBsb"
        path = f"{prefix}/GetData/{self._gateway_id}"
        payload: dict[str, Any] = {
            "useCache": True,
            "zone": int(self._zone),
        }
        if variant == "bsb_browser":
            payload["filter"] = {"progIds": None, "plant": True, "zone": True}
        else:
            path += "?umsys=si"
            payload["filter"] = {
                "notEssentials": False, "plant": True, "zone": True, "dhw": True,
            }
            payload["features"] = FEATURES_PAYLOAD
        return self._request("POST", path, api_variant=variant, json=payload)

    def _log_api_variant(self, variant: _PlantHomeVariant | Literal["flat"]) -> None:
        """Log successful variant changes independently of the request cache."""
        if variant != self._last_logged_variant:
            _LOGGER.info("Selected REMOCON API variant: %s", variant)
            self._last_logged_variant = variant

    def _get_raw(self) -> dict:
        if self._flat_api:
            return self._get_flat_raw()

        # Endpoint and payload compatibility depends on the gateway/controller.
        # Keep the existing SI requests first, then try the browser BSB request.
        # Cache the complete variant because both BSB requests share a prefix.
        variants: list[_PlantHomeVariant] = ["planthome_si", "bsb_si", "bsb_browser"]
        if self._planthome_variant:
            variants.remove(self._planthome_variant)
            variants.insert(0, self._planthome_variant)
        skip_si_variants = False
        for variant in variants:
            if skip_si_variants and variant != "bsb_browser":
                continue
            try:
                data = self._request_planthome_variant(variant)
            except RemoconConnectionError as err:
                if self._planthome_variant == variant:
                    cause = err.__cause__
                    if variant == "bsb_browser" and (
                        isinstance(cause, requests.Timeout)
                        or (
                            isinstance(cause, requests.HTTPError)
                            and cause.response is not None
                            and 500 <= cause.response.status_code < 600
                        )
                    ):
                        # A known browser endpoint need not be rediscovered after
                        # a temporary outage. Keep it for the next regular poll.
                        raise
                    # Preserve rediscovery for the previously supported variants
                    # and for other browser endpoint connection errors.
                    self._planthome_variant = None
                continue
            if (
                variant == "bsb_browser"
                and self._planthome_variant == "bsb_browser"
                and isinstance(data, dict)
                and data.get("ok") is False
            ):
                # A rejected update does not invalidate a confirmed protocol.
                if (
                    isinstance(data.get("message"), str)
                    and data["message"].strip().casefold() == "kommunikationsfehler"
                    and isinstance(data.get("debugMessage"), str)
                    and data["debugMessage"].strip().casefold().startswith("m2m platform error")
                ):
                    raise RemoconConnectionError("REMOCON M2M communication error")
                raise RemoconDataError("REMOCON API rejected data request")
            has_flat_items = (
                isinstance(data, dict)
                and isinstance(data.get("data"), dict)
                and isinstance(data["data"].get("items"), list)
            )
            if has_flat_items:
                # Some gateways return flat items with HTTP 200 from the
                # legacy URL. Continue to the no-umsys fallback so it receives
                # the required flat feature profile.
                self._planthome_variant = None
                return self._get_flat_raw()
            if not isinstance(data, dict) or not data.get("ok", True):
                # Preserve the old break between SI variants, but still allow
                # the browser request before falling back to the flat API.
                skip_si_variants = True
                continue
            legacy = data.get("data", data)
            if isinstance(legacy, dict) and (
                "plantData" in legacy or "zoneData" in legacy
            ):
                self._planthome_variant = variant
                self._flat_api = False
                self._log_api_variant(variant)
                return legacy
            skip_si_variants = True

        # The current R2 endpoint omits ?umsys=si and returns data.items.
        # This path is deliberately a read-only compatibility fallback.
        self._planthome_variant = None
        return self._get_flat_raw()

    @staticmethod
    def _flat_items(items: list[Any]) -> dict[str, Any]:
        mapped = {
            str(item["id"]): item
            for item in items
            if isinstance(item, dict) and item.get("id") is not None
        }
        if not mapped:
            raise RemoconDataError("Flat R2 response contains no valid data items")
        return mapped

    def _get_flat_raw(self, *, use_cache: bool = True) -> dict[str, Any]:
        """Fetch the flat R2 data format, caching the protocol after success."""
        essentials = self._get_flat_item_call(
            {"notEssentials": False, "plant": True, "zone": True, "dhw": True},
            use_cache=use_cache,
        )
        has_relevant_value = any(
            item_id in essentials
            and essentials[item_id].get("value") not in (None, "")
            for item_id in FLAT_RELEVANT_ITEM_IDS
        )
        if not has_relevant_value:
            raise RemoconDataError(
                "Flat R2 response contains no items used by this integration"
            )

        self._planthome_variant = None
        self._flat_api = True
        items = dict(essentials)
        try:
            items.update(self._get_flat_item_call({
                "dhw": False,
                "notEssentials": True,
                "plant": False,
                "progId": 9,
                "zone": False,
            }, use_cache=use_cache))
        except (RemoconConnectionError, RemoconDataError) as err:
            # Status-only items are useful but optional. In particular, an
            # outage here must not prevent initial setup or essential polling.
            _LOGGER.debug("Could not fetch optional flat R2 status items: %s", err)
        self._log_api_variant("flat")
        return items

    def _get_flat_item_call(
        self, filter_data: dict[str, Any], *, use_cache: bool = True
    ) -> dict[str, Any]:
        """Fetch and index one group of flat R2 data items."""
        response = self._request(
            "POST",
            f"/R2/PlantHome/GetData/{self._gateway_id}",
            api_variant="flat",
            json={
                "useCache": use_cache,
                "zone": int(self._zone),
                "filter": filter_data,
                "features": {
                    **FLAT_FEATURES_PAYLOAD,
                    "gatewayId": self._gateway_id,
                    "zones": [{
                        "num": int(self._zone), "name": "Zone", "roomSens": False,
                        "geofenceDeroga": True, "virtInfo": None, "isHidden": False,
                    }],
                },
            },
        )
        if not isinstance(response, dict) or not response.get("ok", True):
            message = response.get("message") if isinstance(response, dict) else None
            raise RemoconDataError(message or "Flat R2 request failed")
        data = response.get("data")
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list) or not items:
            raise RemoconDataError("Flat R2 response contains no data items")
        return self._flat_items(items)

    def _get_system_items(self, item_ids: list[dict]) -> dict[str, Any]:
        path = f"/api/v2/remote/dataItems/{self._gateway_id}/get?umsys=si"
        payload = {
            "useCache": False,
            "items": item_ids,
            "features": FEATURES_PAYLOAD,
            "culture": "de",
        }
        data = self._request("POST", path, json=payload)
        return {item["id"]: item.get("value") for item in data.get("items", [])} if isinstance(data, dict) else {}

    def _get_menu_items(self) -> dict[int, Any]:
        """Read numbered menuItems for flat-R2 diagnostics.

        All IDs in FLAT_MENU_ITEM_IDS are live-verified on the Aerotop MONO
        15.2 ODU gateway, so they are requested in ONE batched call (~3 s).
        If the batch fails (e.g. a different plant where one ID is unsupported
        and 500s the whole request), fall back to per-ID requests so a single
        bad ID cannot break the others.
        Returns {menu_id: item-dict}; missing/failed IDs are absent.
        """
        ids = list(FLAT_MENU_ITEM_IDS)
        try:
            data = self._request(
                "GET",
                f"/api/v2/menuItems/{self._gateway_id}?menuItems={','.join(map(str, ids))}",
            )
            if isinstance(data, list):
                out = {
                    int(item["id"]): item
                    for item in data
                    if isinstance(item, dict) and item.get("id") is not None
                    and int(item["id"]) in set(ids)
                }
                if len(out) == len(ids):
                    return out
                _LOGGER.debug(
                    "Batched menuItems returned %d/%d IDs, falling back to per-ID", len(out), len(ids)
                )
        except (RemoconConnectionError, RemoconDataError) as err:
            _LOGGER.debug("Batched menuItems request failed, falling back to per-ID: %s", err)
        # Fallback: one request per ID (a single unsupported number fails the
        # whole batch with HTTP 500 on some plants).
        out = {}
        for menu_id in ids:
            try:
                data = self._request(
                    "GET",
                    f"/api/v2/menuItems/{self._gateway_id}?menuItems={menu_id}",
                )
            except (RemoconConnectionError, RemoconDataError) as err:
                _LOGGER.debug("menuItem %s unavailable: %s", menu_id, err)
                continue
            items = data if isinstance(data, list) else []
            for item in items:
                if isinstance(item, dict) and item.get("id") == menu_id:
                    out[menu_id] = item
                    break
        return out

    def get_consumption_report(self) -> dict[tuple[int, int], list[float]]:
        """Fetch the EM20 consumption report and index it as {(k, p): [kWh]}.

        Raises RemoconConnectionError/RemoconDataError on failure; callers
        treat metering as optional.
        """
        path = CONSUMPTION_REPORT_PATH.format(gw=self._gateway_id)
        data = self._request("GET", path)
        out: dict[tuple[int, int], list[float]] = {}
        for seq in data if isinstance(data, list) else []:
            if not isinstance(seq, dict):
                continue
            try:
                key = (int(seq["k"]), int(seq["p"]))
            except (KeyError, TypeError, ValueError):
                continue
            try:
                out[key] = [float(v or 0) for v in seq.get("v") or []]
            except (TypeError, ValueError):
                continue
        return out

    def get_data(self) -> RemoconData:
        """Fetch all data and return a RemoconData object."""
        raw = self._get_raw()
        if not isinstance(raw, dict):
            raise RemoconDataError(f"Unexpected data format from API: {type(raw)}")

        if self._flat_api:
            # Some diagnostics are only exposed via the v2 dataItems API, not
            # in the flat PlantHome response (live-verified on Aerotop MONO:
            # HeatingFlowTemp/HeatingFlowOffset answer only with zn=zone).
            try:
                zone_num = int(self._zone)
                sys_items = self._get_system_items([
                    {"id": "HeatingFlowTemp", "zn": zone_num},
                    {"id": "HeatingFlowOffset", "zn": zone_num},
                    {"id": "ChFlowTemp", "zn": 0},
                    {"id": "ChReturnTemp", "zn": 0},
                ])
                for item_id, val in sys_items.items():
                    if val is not None and item_id not in raw:
                        raw[item_id] = {"id": item_id, "value": val}
            except Exception as err:  # noqa: BLE001 - diagnostics are optional
                _LOGGER.debug("v2 system items unavailable: %s", err)
            data = self._flat_data(raw)
            # menuItems: numbered controller parameters (backup heater, HP
            # mode, measured flow temp). Diagnostics only — a failure here
            # must never fail the main poll.
            try:
                menu_items = self._get_menu_items()
            except Exception as err:  # noqa: BLE001 - diagnostics are optional
                _LOGGER.debug("menuItems fetch failed, diagnostics partial: %s", err)
                menu_items = {}
            self._apply_menu_items(data, menu_items)
            # EM20 metering on a slower cadence: only re-fetch when the
            # interval elapsed; between fetches keep the last known values so
            # the energy sensors do not flap to unknown every poll.
            now = time.monotonic()
            if now - self._last_metering_fetch >= METERING_POLL_INTERVAL:
                self._last_metering_fetch = now
                try:
                    report = self.get_consumption_report()
                    self._apply_consumption(
                        data, report, self._last_lifetime_energy, self._lifetime_rollover
                    )
                    self._last_energy = (
                        data.energy_consumed_ch_kwh,
                        data.energy_consumed_dhw_kwh,
                        data.energy_consumed_total_kwh,
                    )
                    self._last_lifetime_energy = (
                        data.energy_consumed_ch_lifetime_kwh,
                        data.energy_consumed_dhw_lifetime_kwh,
                        data.energy_consumed_total_lifetime_kwh,
                    )
                except Exception as err:  # noqa: BLE001 - metering is optional
                    _LOGGER.debug("Consumption report unavailable: %s", err)
                    # Keep last known values on failure too (no flap to unknown).
                    (
                        data.energy_consumed_ch_kwh,
                        data.energy_consumed_dhw_kwh,
                        data.energy_consumed_total_kwh,
                    ) = self._last_energy
                    (
                        data.energy_consumed_ch_lifetime_kwh,
                        data.energy_consumed_dhw_lifetime_kwh,
                        data.energy_consumed_total_lifetime_kwh,
                    ) = self._last_lifetime_energy
            else:
                (
                    data.energy_consumed_ch_kwh,
                    data.energy_consumed_dhw_kwh,
                    data.energy_consumed_total_kwh,
                ) = self._last_energy
                (
                    data.energy_consumed_ch_lifetime_kwh,
                    data.energy_consumed_dhw_lifetime_kwh,
                    data.energy_consumed_total_lifetime_kwh,
                ) = self._last_lifetime_energy
            return data
        plant = raw.get("plantData") or {}
        zone = raw.get("zoneData") or {}

        sys_items: dict[str, Any] = {}
        try:
            sys_items = self._get_system_items([
                {"id": "HeatingCircuitPressure", "zn": 0},
                {"id": "ChFlowTemp", "zn": 0},
            ])
        except Exception as err:
            _LOGGER.debug("Could not fetch system items from v2 API: %s", err)

        ch_comfort = zone.get("chComfortTemp") or {}
        ch_reduced = zone.get("chReducedTemp") or {}
        mode_info = zone.get("mode") or {}

        pressure = sys_items.get("HeatingCircuitPressure")
        flow = sys_items.get("ChFlowTemp")

        dhw_comfort = plant.get("dhwComfortTemp") or {}
        dhw_reduced = plant.get("dhwReducedTemp") or {}
        dhw_mode_info = plant.get("dhwMode") or {}

        return RemoconData(
            comfort_temp=float(ch_comfort.get("value", 0)),
            comfort_temp_min=float(ch_comfort.get("min", 5)),
            comfort_temp_max=float(ch_comfort.get("max", 35)),
            comfort_temp_step=float(ch_comfort.get("step", 0.5)),
            reduced_temp=float(ch_reduced.get("value", 0)),
            desired_temp=float(zone.get("desiredRoomTemp", 0)),
            room_temp=float(zone.get("roomTemp", 0)),
            zone_mode=mode_info.get("value", MODE_AUTOMATIC),
            zone_mode_texts=mode_info.get("allowedOptionTexts", []),
            heating_active=bool(zone.get("isHeatingActive", 0)),
            cooling_active=bool(zone.get("isCoolingActive", 0)),
            heat_or_cool_request=_optional_bool(zone.get("heatOrCoolRequest")),
            outside_temp=float(plant.get("outsideTemp", 0)),
            dhw_temp=float(plant.get("dhwStorageTemp", 0)),
            dhw_comfort_temp=_optional_temperature(
                dhw_comfort.get("value") if isinstance(dhw_comfort, dict) else None
            ),
            dhw_reduced_temp=_optional_temperature(
                dhw_reduced.get("value") if isinstance(dhw_reduced, dict) else None
            ),
            dhw_mode=dhw_mode_info.get("value", 0),
            dhw_enabled=bool(plant.get("dhwEnabled", 0)),
            dhw_available="dhwMode" in plant,
            heat_pump_on=bool(plant.get("heatPumpOn", 0)),
            flame_sensor=_optional_bool(plant.get("flameSensor")),
            system_pressure=float(pressure) if pressure is not None else None,
            flow_temperature=float(flow) if flow is not None else None,
            has_room_sensor=bool(zone.get("hasRoomSensor", 0)),
        )

    @staticmethod
    def _menu_number(menu_items: dict[int, Any], menu_id: int) -> float | None:
        item = menu_items.get(menu_id)
        if not isinstance(item, dict):
            return None
        v = item.get("value")
        if v is None or v == "":
            return None
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        return f if isfinite(f) else None

    @classmethod
    def _apply_menu_items(cls, data: RemoconData, menu_items: dict[int, Any]) -> None:
        """Overlay numbered menuItems onto RemoconData (flat R2 diagnostics).

        Live-verified on Aerotop MONO 15.2 ODU (2026-11-05):
          340 HP mode (0 off, 1 standby, 3 heating, 9/17 defrost, 4 booster),
          348 HP water flow temp (°C), 391 CH flow setpoint (°C),
          341 outside air temp at the HP, 305 DHW storage temp, 119 signal %.
        menuItem 349 is NOT used (raw sentinel 3276.0 on this gateway);
        menuItem 337 (backup heater) returns EMPTY on this plant.
        """
        # 340: heat pump operating mode; 9/17 = defrost, 4/5 = booster heating
        mode = cls._menu_number(menu_items, 340)
        if mode is not None:
            data.hp_mode = int(mode)
            if int(mode) in (9, 17):
                data.defrost_active = True
            if int(mode) in (4, 5):
                data.backup_heater_on = True
        # 348: heat pump water (flow) temperature at the HP outlet,
        # continuousRead=true -> the LIVE measured flow temperature on
        # Aerotop MONO. The v2 HeatingFlowTemp dataItem lags (slow gateway
        # refresh), so menuItem 348 wins when present.
        data.hp_water_temperature = cls._menu_number(menu_items, 348)
        live_flow = cls._menu_number(menu_items, 348)
        if live_flow is not None:
            data.flow_temperature = live_flow
        # 391: CH flow setpoint (backup if ChFlowSetpointTemp missing)
        flow_sp = cls._menu_number(menu_items, 391)
        if flow_sp is not None and data.flow_setpoint_temperature is None:
            data.flow_setpoint_temperature = flow_sp
        # 305: DHW storage temperature (backup if dataItem missing)
        # 341: outside air temperature at the heat pump
        hp_outside = cls._menu_number(menu_items, 341)
        if hp_outside is not None:
            data.hp_outside_temp = hp_outside

    @staticmethod
    def _lifetime_kwh(
        report: dict[tuple[int, int], list[float]], kind: int
    ) -> Optional[float]:
        """Reconstruct a cumulative (lifetime) EM20 kWh counter for one kind.

        The report has no lifetime total, only windowed sequences
        (live-verified on Aerotop MONO 2026-11-05):
          p=4: completed months, the LAST entry being the previous month;
          p=3: previous-month days followed by current-month days to date;
          p=2: last 7 days (a tail of p=3); p=1: last 48 h (a tail of p=2).
        So the lifetime total is sum(p4[:-1]) + sum(p3) — the last p4 month
        bucket is replaced by p3's day-level data to avoid double counting.
        Falls back to lower-resolution sequences on young gateways; None when
        no day/month sequence exists at all.
        """
        months = report.get((kind, CONSUMPTION_PERIOD_MONTHS)) or []
        month_days = report.get((kind, CONSUMPTION_PERIOD_MONTH_DAYS)) or []
        days = report.get((kind, CONSUMPTION_PERIOD_DAYS)) or []
        if month_days:
            total = sum(months[:-1]) + sum(month_days)
        elif months:
            total = sum(months)
        elif days:
            total = sum(days)
        else:
            return None
        return round(total, 4)

    @staticmethod
    def _dropped_prefix(old: list[float], new: list[float]) -> int:
        """Rollover check for a windowed sequence (p=3 day list or p=4 month list).

        Returns m >= 1 when `new` is exactly `old` minus its first m entries
        (new entries may be appended at the end; overlapping values must match
        exactly, no float tolerance). Returns 0 when the lists do not
        prefix-match (factory reset, revised history, glitch).
        """
        # A longer sequence is append-only, and an identical sequence has not
        # advanced. Neither is evidence that the window dropped a prefix. A
        # same-day update can also change only the last bucket; when the prior
        # buckets are unchanged, that is ambiguous with repeated-value rollover.
        if len(new) > len(old) or new == old:
            return 0
        if len(new) == len(old) and len(old) > 1 and new[:-1] == old[:-1]:
            return 0
        for m in range(1, len(old)):
            overlap = len(old) - m
            if new[:overlap] == old[m:]:
                return m
        return 0

    @staticmethod
    def _p3_transition(old: list[float], new: list[float]) -> tuple[int, bool]:
        """Return dropped p3 days and whether the two histories align.

        A shift needs the complete old suffix and at least three stable
        overlapping buckets. The old final bucket may be finalized upward at
        the boundary; all earlier aligned values must still match exactly.
        """
        if not old or not new:
            return 0, False
        if old == new:
            return 0, True
        if len(new) > len(old) and new[: len(old)] == old:
            return 0, True
        if (
            len(new) > len(old)
            and len(old) >= 4
            and new[: len(old) - 1] == old[:-1]
            and new[len(old) - 1] >= old[-1]
        ):
            return 0, True
        if (
            len(new) == len(old)
            and len(old) > 1
            and old[:-1] == new[:-1]
            and new[-1] >= old[-1]
        ):
            return 0, True
        for dropped in range(1, len(old)):
            overlap = len(old) - dropped
            # Require the complete old suffix plus at least one new bucket.
            # This keeps tail truncation from looking like a daily rollover.
            if overlap < 3 or len(new) <= overlap:
                continue
            old_overlap = old[dropped:]
            new_overlap = new[:overlap]
            if new_overlap == old_overlap:
                return dropped, True
            # Only yesterday's aligned bucket may be finalized upward.
            if (
                overlap >= 4
                and new_overlap[:-1] == old_overlap[:-1]
                and new_overlap[-1] >= old_overlap[-1]
            ):
                return dropped, True
        return 0, False

    @classmethod
    def _p4_advance(cls, old: list[float], new: list[float]) -> tuple[int, float]:
        """Return dropped p4 months and value newly included in p4[:-1]."""
        if not old or not new:
            return 0, 0.0
        dropped = cls._dropped_prefix(old, new)
        if not dropped and new[: len(old)] != old:
            return 0, 0.0
        retained = len(old) - dropped
        # A pure trim still represents a confirmed old-month drop, but does not
        # promote the previous newest bucket into p4[:-1] yet.
        if len(new) <= retained:
            return dropped, 0.0
        newly_included = round(sum(new[retained - 1 : -1]), 4)
        return dropped, newly_included

    @classmethod
    def _resolve_lifetime(
        cls,
        value: Optional[float],
        previous: Optional[float],
        new_p3: list[float],
        new_p4: list[float],
        state: dict[str, Any],
        label: str,
    ) -> Optional[float]:
        """Resolve one lifetime counter against the persisted max + rollover state.

        The rollover base offset is applied to the raw value on every poll.
        Before publishing, confirmed p3/p4 prefix drops are added to the base.
        When p4 advances and p3 is continuous, the prior newest p4 month is
        removed from the offset because p3 already represents that month. Publish
        the adjusted total when it is at least the previous max; otherwise clamp
        to the max and warn,
        preserving Home Assistant's TOTAL_INCREASING contract. With no previous
        max, do not infer rollover from persisted history.
        """
        if value is None:
            return None
        base = float(state.get("base") or 0.0)
        adjusted = round(value + base, 4)
        stored_p3 = state.get("p3") or []
        stored_p4 = state.get("p4") or []
        dropped_days, p3_continues = (
            cls._p3_transition(stored_p3, new_p3)
            if previous is not None else (0, False)
        )
        dropped_months, newly_included_months = (
            cls._p4_advance(stored_p4, new_p4)
            if previous is not None else (0, 0.0)
        )
        dropped_energy = (
            sum(stored_p3[:dropped_days]) + sum(stored_p4[:dropped_months])
        )
        # p4 excludes its newest bucket from the lifetime sum. Once p4 advances,
        # newly completed months enter p4[:-1] even though p3 may already cover
        # them. Offset them only when p3 provides verified continuity.
        duplicated_months = newly_included_months if p3_continues else 0.0
        offset_change = round(dropped_energy - duplicated_months, 4)
        if offset_change:
            base = round(base + offset_change, 4)
            state["base"] = base
            _LOGGER.info(
                "EM20 lifetime %s: p3/p4 rollover offset changed by %.4f kWh "
                "(dropped %d day(s), %d month(s); p4 duplicate %.4f)",
                label, offset_change, dropped_days, dropped_months, duplicated_months,
            )
            adjusted = round(base + value, 4)
        if previous is None or adjusted >= previous:
            return adjusted
        return cls._clamp_lifetime(adjusted, previous, label)

    @staticmethod
    def _clamp_lifetime(
        value: Optional[float], previous: Optional[float], label: str
    ) -> Optional[float]:
        """Keep TOTAL_INCREASING semantics: a reconstructed counter must never
        decrease. On a gateway reset (value below the last known one) log a
        warning and keep the last known value."""
        if value is None:
            return None
        if previous is not None and value < previous:
            _LOGGER.warning(
                "EM20 lifetime %s dropped from %.4f to %.4f kWh (gateway reset?); "
                "keeping the last known value to preserve TOTAL_INCREASING",
                label, previous, value,
            )
            return previous
        return value

    @classmethod
    def _apply_consumption(
        cls,
        data: RemoconData,
        report: dict[tuple[int, int], list[float]],
        prev_lifetime: tuple[Optional[float], Optional[float], Optional[float]] = (
            None, None, None,
        ),
        rollover: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        """Store EM20 kWh values from the consumption report.

        The 48 h fields are the sum over the last 48 h of 2-hour buckets
        (windowed totals, unchanged). The *_lifetime_kwh fields reconstruct a
        monotonic cumulative counter from the day/month sequences (see
        _lifetime_kwh), clamped against the previously known value so a
        gateway reset cannot decrease them. When `rollover` is given it is a
        mutable per-kind state ({"ch"/"dhw": {"p3": [...], "p4": [...],
        "base": ...}}) tracking the last p3 day list, the last p4 month list
        and the rollover base offset; the last p3/p4 copies and base are
        updated in place for the persistent store.
        """
        ch = report.get((CONSUMPTION_KIND_CH, CONSUMPTION_PERIOD_BUCKETS)) or []
        dhw = report.get((CONSUMPTION_KIND_DHW, CONSUMPTION_PERIOD_BUCKETS)) or []
        if ch:
            data.energy_consumed_ch_kwh = round(sum(ch), 4)
        if dhw:
            data.energy_consumed_dhw_kwh = round(sum(dhw), 4)
        if ch or dhw:
            data.energy_consumed_total_kwh = round(sum(ch) + sum(dhw), 4)
        ch_p3 = report.get((CONSUMPTION_KIND_CH, CONSUMPTION_PERIOD_MONTH_DAYS)) or []
        dhw_p3 = report.get((CONSUMPTION_KIND_DHW, CONSUMPTION_PERIOD_MONTH_DAYS)) or []
        ch_p4 = report.get((CONSUMPTION_KIND_CH, CONSUMPTION_PERIOD_MONTHS)) or []
        dhw_p4 = report.get((CONSUMPTION_KIND_DHW, CONSUMPTION_PERIOD_MONTHS)) or []
        ch_state: dict[str, Any] = {}
        dhw_state: dict[str, Any] = {}
        if rollover is not None:
            ch_state = rollover.setdefault("ch", {"p3": [], "p4": [], "base": 0.0})
            dhw_state = rollover.setdefault("dhw", {"p3": [], "p4": [], "base": 0.0})
        ch_lt = cls._resolve_lifetime(
            cls._lifetime_kwh(report, CONSUMPTION_KIND_CH),
            prev_lifetime[0], ch_p3, ch_p4, ch_state, "CH total",
        )
        dhw_lt = cls._resolve_lifetime(
            cls._lifetime_kwh(report, CONSUMPTION_KIND_DHW),
            prev_lifetime[1], dhw_p3, dhw_p4, dhw_state, "DHW total",
        )
        if rollover is not None:
            if ch_p3:
                ch_state["p3"] = list(ch_p3)
            if dhw_p3:
                dhw_state["p3"] = list(dhw_p3)
            if ch_p4:
                ch_state["p4"] = list(ch_p4)
            if dhw_p4:
                dhw_state["p4"] = list(dhw_p4)
        if ch_lt is not None:
            data.energy_consumed_ch_lifetime_kwh = ch_lt
        if dhw_lt is not None:
            data.energy_consumed_dhw_lifetime_kwh = dhw_lt
        if ch_lt is not None or dhw_lt is not None:
            total_lt = cls._clamp_lifetime(
                round((ch_lt or 0.0) + (dhw_lt or 0.0), 4),
                prev_lifetime[2],
                "total",
            )
            if total_lt is not None:
                data.energy_consumed_total_lifetime_kwh = total_lt

    @staticmethod
    def _flat_data(items: dict[str, Any]) -> RemoconData:
        def value(key: str, attr: str = "value") -> Any:
            item = items.get(key, {})
            return item.get(attr) if isinstance(item, dict) else None

        def number(key: str, default: float = 0.0, attr: str = "value") -> float:
            try:
                value_ = value(key, attr)
                return default if value_ is None or value_ == "" else float(value_)
            except (TypeError, ValueError):
                return default

        def boolean(key: str) -> bool:
            v = value(key)
            if isinstance(v, str):
                return v.strip().lower() in {"1", "true", "yes", "on"}
            return bool(v)

        mode = value("ZoneMode")
        try:
            mode = int(mode)
        except (TypeError, ValueError):
            mode = MODE_AUTOMATIC
        mode_item = items.get("ZoneMode", {})
        opts = mode_item.get("optTexts", []) if isinstance(mode_item, dict) else []
        request = boolean("ZoneHeatRequest")
        request_value = value("ZoneHeatRequest")
        pump_value = value("IsHeatingPumpOn")
        try:
            plant_mode_value = value("PlantMode")
            plant_mode = int(plant_mode_value)
        except (TypeError, ValueError):
            plant_mode_value = None
            plant_mode = -1
        if request_value is None or plant_mode_value is None:
            heating_active = None
            cooling_active = None
        else:
            heating_active = request and plant_mode != 3
            cooling_active = request and plant_mode == 3
        # DHW mode texts
        dhw_mode_val = int(number("DhwMode"))
        dhw_mode_map = {0: "disabled", 1: "timed", 2: "continuous"}
        dhw_mode_text = dhw_mode_map.get(dhw_mode_val, "")

        # DHW boost flag
        dhw_boost = boolean("IsDhwBoost")

        # Quiet mode flag
        quiet_mode = boolean("IsQuite")

        # DHW temp bounds from items
        dhw_comf_min = number("DhwTimeProgComfortTemp", 35.0, "min")
        dhw_comf_max = number("DhwTimeProgComfortTemp", 65.0, "max")
        dhw_comf_step = number("DhwTimeProgComfortTemp", 1.0, "step")
        dhw_red_min = number("DhwTimeProgEconomyTemp", 30.0, "min")
        dhw_red_max = number("DhwTimeProgEconomyTemp", 55.0, "max")
        dhw_red_step = number("DhwTimeProgEconomyTemp", 1.0, "step")

        # Zone mode text
        zone_mode_texts = [str(x) for x in opts] if isinstance(opts, list) else []
        zone_mode_text = (
            zone_mode_texts[mode]
            if isinstance(mode, int) and 0 <= mode < len(zone_mode_texts)
            else ""
        )

        # Plant mode text
        plant_mode_map = {
            0: "summer", 1: "winter", 2: "heating_only",
            3: "cooling", 5: "off",
        }
        plant_mode_text = plant_mode_map.get(plant_mode, "")

        return RemoconData(
            comfort_temp=number("ZoneComfortTemp"),
            comfort_temp_min=number("ZoneComfortTemp", 5.0, "min"),
            comfort_temp_max=number("ZoneComfortTemp", 35.0, "max"),
            comfort_temp_step=number("ZoneComfortTemp", 0.5, "step"),
            reduced_temp=number("ZoneEconomyTemp"),
            desired_temp=number("ZoneDesiredTemp"),
            room_temp=number("ZoneMeasuredTemp"),
            zone_mode=mode,
            zone_mode_texts=zone_mode_texts,
            zone_mode_text=zone_mode_text,
            heating_active=heating_active,
            cooling_active=cooling_active,
            heat_or_cool_request=_optional_bool(request_value),
            outside_temp=number("OutsideTemp"),
            dhw_temp=number("DhwStorageTemperature"),
            dhw_comfort_temp=_optional_temperature(value("DhwTimeProgComfortTemp")),
            dhw_reduced_temp=_optional_temperature(value("DhwTimeProgEconomyTemp")),
            dhw_mode=dhw_mode_val,
            dhw_enabled=dhw_mode_val > 0,
            dhw_available="DhwMode" in items,
            dhw_boost=dhw_boost,
            dhw_boost_available="IsDhwBoost" in items,
            dhw_comfort_temp_min=dhw_comf_min,
            dhw_comfort_temp_max=dhw_comf_max,
            dhw_comfort_temp_step=dhw_comf_step,
            dhw_reduced_temp_min=dhw_red_min,
            dhw_reduced_temp_max=dhw_red_max,
            dhw_reduced_temp_step=dhw_red_step,
            dhw_mode_text=dhw_mode_text,
            plant_mode=plant_mode,
            plant_mode_text=plant_mode_text,
            quiet_mode=quiet_mode,
            heat_pump_on=(
                boolean("IsHeatingPumpOn") if pump_value is not None else None
            ),
            # No verified burner-state item is available for flat R2 gateways.
            flame_sensor=None,
            system_pressure=(
                number("HeatingCircuitPressure")
                if value("HeatingCircuitPressure") is not None
                else None
            ),
            # Measured flow temperature at the heat pump outlet. Live-verified on
            # Aerotop MONO 15.2 ODU: menuItem 348 (T_13.8.1, continuousRead=true)
            # is the truly live sensor; the v2 dataItem HeatingFlowTemp (zn=zone)
            # is only refreshed by the gateway on a slow cadence and can lag.
            # ChFlowTemp is tried as a fallback for other GALEVO plants.
            # menuItem 349 is deliberately NOT used (raw sentinel 3276.0 here).
            flow_temperature=(
                number("HeatingFlowTemp")
                if value("HeatingFlowTemp") is not None
                else (number("ChFlowTemp") if value("ChFlowTemp") is not None
                      else (number("ChFlowSetpointTemp")
                            if value("ChFlowSetpointTemp") is not None else None))
            ),
            flow_setpoint_temperature=(
                number("ChFlowSetpointTemp")
                if value("ChFlowSetpointTemp") is not None
                else None
            ),
            return_temperature=(
                number("ChReturnTemp")
                if value("ChReturnTemp") is not None
                else None
            ),
            power_w=(
                number("HpElectricPower")
                if value("HpElectricPower") is not None
                else None
            ),
            compressor_freq_hz=(
                number("HpCompressorFreq")
                if value("HpCompressorFreq") is not None
                else None
            ),
            dhw_heating_rod_on=(
                _optional_bool(value("IsResistorOn"))
                if value("IsResistorOn") is not None
                else None
            ),
            defrost_active=(
                _optional_bool(value("DefrostActive"))
                if value("DefrostActive") is not None
                else None
            ),
            dhw_request=(
                _optional_bool(value("DhwHeatRequest"))
                if value("DhwHeatRequest") is not None
                else None
            ),
            heating_curve_offset=(
                number("HeatingFlowOffset")
                if value("HeatingFlowOffset") is not None
                else None
            ),
            has_room_sensor=value("ZoneMeasuredTemp") is not None,
        )

    @staticmethod
    def _current_temperature(raw: Any, section: str, key: str) -> float:
        """Require a finite current setpoint before building a write payload."""
        section_data = raw.get(section) if isinstance(raw, dict) else None
        item = section_data.get(key) if isinstance(section_data, dict) else None
        value = item.get("value") if isinstance(item, dict) else None
        message = f"Missing or invalid current temperature: {section}.{key}.value"
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            raise RemoconDataError(message)
        try:
            temperature = float(value)
        except (TypeError, ValueError, OverflowError) as err:
            raise RemoconDataError(message) from err
        if not isfinite(temperature):
            raise RemoconDataError(message)
        return temperature

    # ------------------------------------------------------------------
    # Weekly time programs (R2 PlantTimeProg) — HAR-verified read/write.
    # ------------------------------------------------------------------

    @staticmethod
    def _time_prog_payload(prog_id: int) -> dict[str, Any]:
        return {
            "progId": prog_id,
            "features": {**FLAT_FEATURES_PAYLOAD, "gatewayId": ""},
            "filters": {
                "timeProg": True,
                "temperatures": True,
                "automaticThermoregulation": True,
            },
            "useCache": False,
        }

    def get_time_prog(self, prog_id: int) -> dict[str, Any] | None:
        """Read one weekly time program via R2 PlantTimeProg/GetData.

        Returns the ``data`` dict (containing ``timeProg.weeklyPlan`` and
        metadata such as ``allowedTemp``/``maxSwitches``), or None when the
        gateway has no real program for this id.
        """
        if not self._flat_api:
            raise RemoconDataError("Time programs require the flat R2 API")
        payload = self._time_prog_payload(prog_id)
        payload["features"]["gatewayId"] = self._gateway_id
        response = self._request(
            "POST",
            f"/R2/PlantTimeProg/GetData/{self._gateway_id}?umsys=si",
            api_variant="flat",
            json=payload,
        )
        if not isinstance(response, dict) or not response.get("ok", True):
            return None
        data = response.get("data")
        if not isinstance(data, dict):
            return None
        time_prog = data.get("timeProg")
        if not isinstance(time_prog, dict):
            return None
        weekly = time_prog.get("weeklyPlan")
        if not isinstance(weekly, dict) or not weekly.get("plans"):
            return None
        return data

    def get_time_progs(self) -> dict[int, Any]:
        """Read all relevant weekly programs; carry over the last good read
        when a single program is temporarily unreadable."""
        result: dict[int, Any] = dict(self._last_time_progs)
        candidate_ids = (*TIME_PROG_HEATING_IDS, TIME_PROG_DHW_ID,
                         *TIME_PROG_BUFFER_CANDIDATE_IDS)
        for prog_id in candidate_ids:
            try:
                data = self.get_time_prog(prog_id)
            except (RemoconConnectionError, RemoconDataError) as err:
                _LOGGER.debug("Time program %s unreadable: %s", prog_id, err)
                continue
            if data is None:
                result.pop(prog_id, None)
                continue
            # Reject placeholder plans (gateway answers those for progIds
            # without a real program): every day carries a single slice.
            weekly = data["timeProg"]["weeklyPlan"]
            plans = weekly.get("plans") or []
            day_slice_counts = [
                len(_as_dict(d).get("slices") or [])
                for p in plans for d in (_as_dict(p).get("days") or [])
            ]
            if (
                prog_id in TIME_PROG_BUFFER_CANDIDATE_IDS
                and day_slice_counts
                and max(day_slice_counts) <= 1
            ):
                result.pop(prog_id, None)
                continue
            result[prog_id] = data
        self._last_time_progs = result
        return result

    @staticmethod
    def _minutes_to_str(minutes: int) -> str:
        return f"{minutes // 60:02d}:{minutes % 60:02d}"

    @staticmethod
    def _str_to_minutes(value: Any) -> int:
        text = str(value).strip()
        parts = text.split(":")
        if len(parts) != 2:
            raise ValueError(f"Invalid time {value!r}, expected HH:MM")
        hours, minutes = int(parts[0]), int(parts[1])
        if not (0 <= hours <= 23 and 0 <= minutes <= 59):
            raise ValueError(f"Invalid time {value!r}, expected HH:MM")
        return hours * 60 + minutes

    @staticmethod
    def _merged_day_slices(weekly: dict[str, Any]) -> dict[int, list[dict[str, Any]]]:
        """Merge each weekday's slices across ALL plan entries of a weeklyPlan.

        The gateway may split one weekday over several entries of
        ``weeklyPlan.plans``; extending (not overwriting) keeps every slice.
        Each day's slices are sorted by their ``from`` minute so the read
        and write paths can never disagree about a day's slices.
        """
        day_slices: dict[int, list[dict[str, Any]]] = {}
        for plan in weekly.get("plans") or []:
            for day_num, slices in iter_plan_days(plan):
                day_slices.setdefault(day_num, []).extend(
                    s for s in slices if isinstance(s, dict)
                )
        for slices in day_slices.values():
            slices.sort(key=lambda s: _int_or(_as_dict(s).get("from"), 0))
        return day_slices

    @staticmethod
    def _time_prog_comfort_blocks(weekly: dict[str, Any], day: int) -> list[tuple[int, int]]:
        """Extract one day's comfort blocks from the merged schedule plan."""
        allowed = weekly.get("allowedTemp") or [0, 1]
        if 1 not in allowed:
            return []
        comfort_idx = allowed.index(1)
        slices = RemoconClient._merged_day_slices(weekly).get(day, [])
        blocks: list[tuple[int, int]] = []
        open_start: int | None = None
        for schedule_slice in slices:
            start = _int_or(schedule_slice.get("from"), 0)
            temp = _int_or(schedule_slice.get("temp"), 0)
            if temp == comfort_idx and open_start is None:
                open_start = start
            elif temp != comfort_idx and open_start is not None:
                blocks.append((open_start, start))
                open_start = None
        return blocks

    @_serialize_schedule_write
    def set_time_prog_slice(
        self, prog_id: int, day: int, comfort_start: str, comfort_end: str
    ) -> None:
        """Replace one day's slices with a single comfort block, exactly like
        the web UI: [{0: reduced}, {start: comfort}, {end: reduced}].

        The whole weeklyPlan is rebuilt (days with identical slices grouped
        into one plan entry) and POSTed to SetTimeProg, then read back.
        """
        if prog_id not in TIME_PROG_WRITABLE_IDS:
            raise RemoconDataError(
                f"Time program {prog_id} is not writable on this gateway"
            )
        if not (0 <= day <= 6):
            raise RemoconDataError(f"Invalid day {day}, expected 0 (Sunday) - 6")
        start = self._str_to_minutes(comfort_start)
        end = self._str_to_minutes(comfort_end)
        if start >= end:
            raise RemoconDataError(
                f"Comfort start ({comfort_start}) must be before end ({comfort_end})"
            )

        current = self.get_time_prog(prog_id)
        if current is None:
            raise RemoconDataError(f"Time program {prog_id} is not available")
        time_prog = current["timeProg"]
        weekly = time_prog["weeklyPlan"]
        allowed_temp = weekly.get("allowedTemp") or [0, 1]
        if 1 not in allowed_temp:
            raise RemoconDataError("Gateway program has no comfort temperature level")
        reduced_idx = allowed_temp.index(0) if 0 in allowed_temp else 0
        comfort_idx = allowed_temp.index(1)
        max_switches = _int_or(weekly.get("maxSwitches"), 6)
        if max_switches <= 0:
            # Live gateways report maxSwitches: 0 even though they accept
            # writes; 0 must not be treated as "no switches allowed".
            max_switches = 6
        # 3 slices = 2 switches for a single comfort block; the web UI pads
        # with a trailing reduced slice when maxSwitches allows more.
        if 2 > max_switches:
            raise RemoconDataError(
                f"Program allows only {max_switches} switches per day"
            )

        new_slices = [
            {"from": 0, "temp": reduced_idx},
            {"from": start, "temp": comfort_idx},
            {"from": end, "temp": reduced_idx},
        ]
        # Merge each day's slices across ALL plan entries (a weekday may be
        # split over several entries) before replacing the target day, so
        # unaffected days keep their full slice list.
        day_slices = self._merged_day_slices(weekly)
        day_slices[day] = new_slices
        self._write_time_prog(prog_id, weekly, day_slices, day, new_slices)

    @_serialize_schedule_write
    def set_time_prog_day_block(
        self, prog_id: int, day: int, part: str, minutes: int
    ) -> None:
        """Update the first block endpoint using a fresh plan under the write lock."""
        if prog_id not in TIME_PROG_WRITABLE_IDS:
            raise RemoconDataError(
                f"Time program {prog_id} is not writable on this gateway"
            )
        if part not in {"start", "end"}:
            raise ValueError("Schedule endpoint part must be 'start' or 'end'")
        if not (0 <= day <= 6):
            raise RemoconDataError(f"Invalid day {day}, expected 0 (Sunday) - 6")
        current = self.get_time_prog(prog_id)
        if current is None:
            raise RemoconDataError(f"Time program {prog_id} is not available")
        if not (0 <= minutes < 24 * 60):
            raise ValueError(f"Invalid minute value {minutes}, expected 0-1439")
        weekly = current["timeProg"]["weeklyPlan"]
        blocks = self._time_prog_comfort_blocks(weekly, day) or [(0, 0)]
        start, end = blocks[0]
        if part == "start":
            start = minutes
        else:
            end = minutes
        if start >= end:
            raise ValueError(
                f"Comfort start ({self._minutes_to_str(start)}) must be before end "
                f"({self._minutes_to_str(end)})"
            )
        blocks[0] = (start, end)
        self._validate_time_prog_blocks(blocks)
        self._write_time_prog_day_blocks(
            prog_id, day, blocks, current
        )

    @_serialize_schedule_write
    def set_time_prog_day_blocks(
        self, prog_id: int, day: int, blocks: list[tuple[str, str]]
    ) -> None:
        """Replace one day's slices with ALL given comfort blocks:
        [{0: reduced}, {s1: comfort}, {e1: reduced}, {s2: comfort}, ...].

        Unlike set_time_prog_slice (single block), the day's additional
        blocks are preserved. ``blocks`` must be sorted, non-overlapping
        (start before end) HH:MM pairs, and 2*len(blocks) switches must fit
        into the program's maxSwitches. Only the target day changes; every
        other day's merged slices are kept as-is.
        """
        parsed = self._parse_time_prog_blocks(prog_id, day, blocks)
        current = self.get_time_prog(prog_id)
        if current is None:
            raise RemoconDataError(f"Time program {prog_id} is not available")
        self._write_time_prog_day_blocks(prog_id, day, parsed, current)

    @staticmethod
    def _parse_time_prog_blocks(
        prog_id: int, day: int, blocks: list[tuple[str, str]]
    ) -> list[tuple[int, int]]:
        if prog_id not in TIME_PROG_WRITABLE_IDS:
            raise RemoconDataError(
                f"Time program {prog_id} is not writable on this gateway"
            )
        if not (0 <= day <= 6):
            raise RemoconDataError(f"Invalid day {day}, expected 0 (Sunday) - 6")
        if not blocks:
            raise RemoconDataError("At least one time block is required")
        parsed: list[tuple[int, int]] = []
        for start, end in blocks:
            start_m = RemoconClient._str_to_minutes(start)
            end_m = RemoconClient._str_to_minutes(end)
            if start_m >= end_m:
                raise RemoconDataError(
                    f"Block start ({start}) must be before end ({end})"
                )
            parsed.append((start_m, end_m))
        RemoconClient._validate_time_prog_blocks(parsed)
        return parsed

    @staticmethod
    def _validate_time_prog_blocks(blocks: list[tuple[int, int]]) -> None:
        for (start1, end1), (start2, _) in zip(blocks, blocks[1:]):
            if start2 < end1:
                raise RemoconDataError(
                    "Time blocks must be sorted and must not overlap"
                )

    def _write_time_prog_day_blocks(
        self,
        prog_id: int,
        day: int,
        blocks: list[tuple[int, int]],
        current: dict[str, Any],
    ) -> None:
        weekly = current["timeProg"]["weeklyPlan"]
        allowed_temp = weekly.get("allowedTemp") or [0, 1]
        if 1 not in allowed_temp:
            raise RemoconDataError("Gateway program has no comfort temperature level")
        reduced_idx = allowed_temp.index(0) if 0 in allowed_temp else 0
        comfort_idx = allowed_temp.index(1)
        max_switches = _int_or(weekly.get("maxSwitches"), 6)
        if max_switches <= 0:
            # Live gateways report maxSwitches: 0 even though they accept
            # writes; 0 must not be treated as "no switches allowed".
            max_switches = 6
        if 2 * len(blocks) > max_switches:
            raise RemoconDataError(
                f"{len(blocks)} blocks need {2 * len(blocks)} switches, "
                f"program allows {max_switches}"
            )

        new_slices = [{"from": 0, "temp": reduced_idx}]
        for start_m, end_m in blocks:
            new_slices.append({"from": start_m, "temp": comfort_idx})
            new_slices.append({"from": end_m, "temp": reduced_idx})
        day_slices = self._merged_day_slices(weekly)
        day_slices[day] = new_slices
        self._write_time_prog(prog_id, weekly, day_slices, day, new_slices)

    def _write_time_prog(
        self,
        prog_id: int,
        weekly: dict[str, Any],
        day_slices: dict[int, list[dict[str, Any]]],
        verify_day: int,
        expected_slices: list[dict[str, Any]],
    ) -> None:
        """POST a rebuilt weeklyPlan and verify the target day by read-back.

        ``day_slices`` maps weekdays to their slice lists; days with
        identical slices are regrouped into one plan entry (web UI shape),
        preserving the gateway's native flat/per-day plan shape.
        """
        allowed_temp = weekly.get("allowedTemp") or [0, 1]
        reduced_idx = allowed_temp.index(0) if 0 in allowed_temp else 0
        default_slices = [{"from": 0, "temp": reduced_idx}]
        # Ensure every weekday has an entry, even if the gateway's plan
        # omitted it (KeyError otherwise when regrouping).
        for day_num in range(7):
            day_slices.setdefault(day_num, default_slices)

        # Regroup days with identical slices into plan entries (web UI shape).
        groups: list[tuple[tuple, list[int]]] = []
        for day_num in range(7):
            slices = day_slices.get(day_num, default_slices)
            key = tuple(
                (_as_dict(s).get("from"), _as_dict(s).get("temp")) for s in slices
            )
            for group_key, days in groups:
                if group_key == key:
                    days.append(day_num)
                    break
            else:
                groups.append((key, [day_num]))
        # Preserve the gateway's native plan shape: flat plans use
        # {"days": [ints], "slices": [...]} at plan level; only per-day-dict
        # plans regroup identical days into per-day entries.
        native_flat = any(
            not isinstance(d, dict)
            for p in weekly.get("plans") or []
            for d in (_as_dict(p).get("days") or [])
        )
        if native_flat:
            plans = [
                {"days": days, "slices": day_slices[days[0]]}
                for _, days in groups
            ]
        else:
            plans = [
                {"days": [{"day": d, "slices": day_slices[d]} for d in days]}
                for _, days in groups
            ]

        payload = self._time_prog_payload(prog_id)
        payload["features"]["gatewayId"] = self._gateway_id
        payload["timeProg"] = {
            "progId": prog_id,
            "weeklyPlan": {**weekly, "plans": plans},
        }
        response = self._request(
            "POST",
            f"/R2/PlantTimeProg/SetTimeProg/{self._gateway_id}?umsys=si",
            api_variant="flat",
            json=payload,
        )
        if not isinstance(response, dict) or not response.get("ok", True):
            message = response.get("message") if isinstance(response, dict) else None
            raise RemoconDataError(message or "SetTimeProg rejected the write")

        # Read-back verification against the merged slices of the target day.
        want = [(_as_dict(s).get("from"), _as_dict(s).get("temp")) for s in expected_slices]
        for attempt in range(3):
            verified = self.get_time_prog(prog_id)
            if verified is not None:
                verified_weekly = _as_dict(verified["timeProg"]).get("weeklyPlan") or {}
                got_slices = self._merged_day_slices(verified_weekly).get(verify_day, [])
                got = [(_as_dict(s).get("from"), _as_dict(s).get("temp")) for s in got_slices]
                if got == want:
                    self._last_time_progs[prog_id] = verified
                    return
            time.sleep(1)
        raise RemoconDataError(
            f"Write to time program {prog_id} day {verify_day} could not be confirmed"
        )

    @_serialize_schedule_write
    def set_time_prog_week(
        self, prog_id: int, blocks: list[tuple[str, str]]
    ) -> None:
        """Apply the same comfort blocks to every day of the week.

        ``blocks`` is a list of (start, end) HH:MM pairs (max
        SCHEDULE_MAX_BLOCKS); each day becomes reduced/comfort/.../reduced.
        """
        if prog_id not in TIME_PROG_WRITABLE_IDS:
            raise RemoconDataError(
                f"Time program {prog_id} is not writable on this gateway"
            )
        if not blocks:
            raise RemoconDataError("At least one time block is required")
        if len(blocks) > SCHEDULE_MAX_BLOCKS:
            raise RemoconDataError(
                f"At most {SCHEDULE_MAX_BLOCKS} time blocks are supported"
            )
        parsed = []
        for start, end in blocks:
            start_m = self._str_to_minutes(start)
            end_m = self._str_to_minutes(end)
            if start_m >= end_m:
                raise RemoconDataError(
                    f"Block start ({start}) must be before end ({end})"
                )
            parsed.append((start_m, end_m))
        parsed.sort()
        for (s1, e1), (s2, _) in zip(parsed, parsed[1:]):
            if s2 < e1:
                raise RemoconDataError("Time blocks must not overlap")

        current = self.get_time_prog(prog_id)
        if current is None:
            raise RemoconDataError(f"Time program {prog_id} is not available")
        weekly = current["timeProg"]["weeklyPlan"]
        allowed_temp = weekly.get("allowedTemp") or [0, 1]
        if 1 not in allowed_temp:
            raise RemoconDataError("Gateway program has no comfort temperature level")
        reduced_idx = allowed_temp.index(0) if 0 in allowed_temp else 0
        comfort_idx = allowed_temp.index(1)
        max_switches = _int_or(weekly.get("maxSwitches"), 6)
        if max_switches <= 0:
            # Live gateways report maxSwitches: 0 even though they accept
            # writes; 0 must not be treated as "no switches allowed".
            max_switches = 6
        if 2 * len(parsed) > max_switches:
            raise RemoconDataError(
                f"{len(parsed)} blocks need {2 * len(parsed)} switches, "
                f"program allows {max_switches}"
            )

        new_slices = [{"from": 0, "temp": reduced_idx}]
        for start_m, end_m in parsed:
            new_slices.append({"from": start_m, "temp": comfort_idx})
            new_slices.append({"from": end_m, "temp": reduced_idx})

        day_slices = {day: new_slices for day in range(7)}
        native_flat = any(
            not isinstance(d, dict)
            for p in weekly.get("plans") or []
            for d in (_as_dict(p).get("days") or [])
        )
        if native_flat:
            plans = [{"days": list(range(7)), "slices": new_slices}]
        else:
            plans = [{"days": [{"day": d, "slices": new_slices} for d in range(7)]}]

        payload = self._time_prog_payload(prog_id)
        payload["features"]["gatewayId"] = self._gateway_id
        payload["timeProg"] = {
            "progId": prog_id,
            "weeklyPlan": {**weekly, "plans": plans},
        }
        response = self._request(
            "POST",
            f"/R2/PlantTimeProg/SetTimeProg/{self._gateway_id}?umsys=si",
            api_variant="flat",
            json=payload,
        )
        if not isinstance(response, dict) or not response.get("ok", True):
            message = response.get("message") if isinstance(response, dict) else None
            raise RemoconDataError(message or "SetTimeProg rejected the write")

        for attempt in range(3):
            verified = self.get_time_prog(prog_id)
            if verified is not None:
                want = [(s["from"], s["temp"]) for s in new_slices]
                seen_days: set[int] = set()
                ok = True
                for plan in _as_dict(verified["timeProg"]["weeklyPlan"]).get("plans") or []:
                    for day_num, slices in iter_plan_days(plan):
                        seen_days.add(day_num)
                        got = [(_as_dict(s).get("from"), _as_dict(s).get("temp"))
                               for s in slices]
                        if got != want:
                            ok = False
                if ok and seen_days == set(range(7)):
                    self._last_time_progs[prog_id] = verified
                    return
            time.sleep(1)
        raise RemoconDataError(
            f"Write to time program {prog_id} could not be confirmed"
        )

    def set_zone_temperatures(
        self, comfort: float | None = None, reduced: float | None = None
    ) -> None:
        """Set comfort and/or reduced temperature."""
        raw = self._get_raw()
        self._require_legacy_write_api()
        # Both current setpoints are required by the API's "old" payload,
        # even when both new temperatures were supplied by the caller.
        old_comf = self._current_temperature(raw, "zoneData", "chComfortTemp")
        old_econ = self._current_temperature(raw, "zoneData", "chReducedTemp")

        new_comf = comfort if comfort is not None else old_comf
        new_econ = reduced if reduced is not None else old_econ

        path = (
            f"/api/v2/remote/bsbZones/{self._gateway_id}"
            f"/{self._zone}/temperatures?isCooling=false"
        )
        self._request("POST", path, json={
            "new": {"comf": new_comf, "econ": new_econ},
            "old": {"comf": old_comf, "econ": old_econ},
        })

    def set_zone_mode(self, mode: int) -> None:
        """Set zone operation mode."""
        raw = self._get_raw()
        self._require_legacy_write_api()
        if not isinstance(raw, dict):
            raw = {}
        zone = raw.get("zoneData") or {}
        mode_info = zone.get("mode") or {}
        old_mode = mode_info.get("value", MODE_AUTOMATIC)

        path = (
            f"/api/v2/remote/bsbZones/{self._gateway_id}"
            f"/{self._zone}/mode?isCooling=false"
        )
        self._request("POST", path, json={"new": mode, "old": old_mode})

    def set_dhw_temperature(
        self, comfort: float | None = None, reduced: float | None = None
    ) -> None:
        """Set DHW temperatures."""
        raw = self._get_raw()
        self._require_legacy_write_api()
        old_comf = self._current_temperature(raw, "plantData", "dhwComfortTemp")
        old_econ = self._current_temperature(raw, "plantData", "dhwReducedTemp")

        new_comf = comfort if comfort is not None else old_comf
        new_econ = reduced if reduced is not None else old_econ

        path = f"/api/v2/remote/bsbPlantData/{self._gateway_id}/dhwTemp"
        self._request("POST", path, json={
            "new": {"comf": new_comf, "econ": new_econ},
            "old": {"comf": old_comf, "econ": old_econ},
        })

    def set_dhw_mode(self, mode: int) -> None:
        """Set DHW mode: 0=off, 1=on."""
        # No verified write mapping exists for the flat R2 API yet.
        self._get_raw()
        self._require_legacy_write_api()
        path = f"/api/v2/remote/bsbPlantData/{self._gateway_id}/dhwMode"
        self._request("POST", path, json={"new": mode})

    def _require_legacy_write_api(self) -> None:
        """Prevent legacy writes when the gateway only exposes flat R2 data."""
        if self._flat_api:
            raise RemoconDataError(
                "Control is disabled because this gateway uses the unverified flat R2 API"
            )

    # ------------------------------------------------------------------
    # Flat R2 write methods (Aerotop MONO and similar gateways)
    # Based on PR #11 (markuszytek) and PR #13 (Mapfi891) patterns.
    # ------------------------------------------------------------------

    def _get_flat_items_cached(self) -> dict[str, Any]:
        """Fetch current flat R2 items for building write payloads."""
        if not self._flat_api:
            # Ensure we know the protocol before writing
            self._get_raw()
        if not self._flat_api:
            raise RemoconDataError(
                "Flat R2 write requires a flat R2 gateway"
            )
        return self._get_flat_raw(use_cache=False)

    def _flat_features(self) -> dict[str, Any]:
        """Build the gateway-specific feature profile used by R2 writes."""
        return {
            **FLAT_FEATURES_PAYLOAD,
            "gatewayId": self._gateway_id,
            "zones": [{
                "num": int(self._zone),
                "name": "Zone",
                "roomSens": False,
                "geofenceDeroga": True,
                "virtInfo": None,
                "isHidden": False,
            }],
        }

    def _v2_features(self) -> dict[str, Any]:
        """Feature profile required by the v2 dataItems get/set API."""
        zone = int(self._zone)
        return {
            **FEATURES_PAYLOAD,
            "gatewayId": self._gateway_id,
            "zones": [{
                "num": zone,
                "name": "",
                "roomSens": False,
                "geofenceDeroga": False,
                "virtInfo": None,
                "isHidden": False,
            }],
        }

    def _get_v2_data_items(self, item_ids: list[str], zone: int) -> dict[str, Any]:
        """Read current v2 data items uncached (get uses `zn` per item)."""
        path = f"/api/v2/remote/dataItems/{self._gateway_id}/get?umsys=si"
        payload = {
            "useCache": False,
            "items": [{"id": item_id, "zn": zone} for item_id in item_ids],
            "features": self._v2_features(),
            "culture": "de",
        }
        data = self._request("POST", path, json=payload)
        if not isinstance(data, dict):
            raise RemoconDataError("Invalid v2 dataItems response")
        return {
            str(item["id"]): item
            for item in data.get("items", [])
            if isinstance(item, dict) and item.get("id") is not None
        }

    def _set_v2_data_items(self, writes: list[dict[str, Any]]) -> None:
        """Write v2 data items (set uses `zone` per item and needs prevValue)."""
        path = f"/api/v2/remote/dataItems/{self._gateway_id}/set?umsys=si"
        response = self._request(
            "POST",
            path,
            json={"items": writes, "features": self._v2_features()},
        )
        if isinstance(response, dict) and response.get("success") is False:
            raise RemoconDataError("Remocon-Net rejected the write request")

    def _set_flat_data_item(
        self,
        item_id: str,
        value: Any,
        zone: int,
        *,
        temperature_name: str | None = None,
    ) -> None:
        """Write one item on flat-R2 gateways via the validated v2 dataItems API.

        /R2/PlantZone/Save and /R2/PlantMenu/Save do not exist for GALEVO
        family gateways (404); the v2 dataItems set endpoint is the
        real-device-validated write path (upstream issue #22).
        """
        current = self._get_v2_data_items([item_id], zone)
        item = current.get(item_id)
        if not isinstance(item, dict):
            raise RemoconDataError(
                f"Item {item_id} is not available on this gateway"
            )
        if temperature_name is not None:
            value = self._validate_temperature(
                value,
                float(item.get("min") or 0),
                float(item.get("max") or 99),
                float(item.get("step") or 0.5),
                temperature_name,
            )
        self._set_v2_data_items([{
            "id": item_id,
            "prevValue": item.get("value"),
            "value": value,
            "zone": zone,
        }])
        self._confirm_v2_write(item_id, value, zone)

    def _confirm_v2_write(
        self, item_id: str, expected_value: Any, zone: int, max_retries: int = 3
    ) -> None:
        """Confirm a v2 write with an uncached v2 re-read."""
        import time

        _LOGGER.debug("Confirming v2 write %s=%s (zone %s)", item_id, expected_value, zone)
        for attempt in range(max_retries):
            try:
                current = self._get_v2_data_items([item_id], zone)
                actual = (current.get(item_id) or {}).get("value")
                _LOGGER.debug(
                    "V2 confirmation attempt %d: %s present=%s actual=%s expected=%s",
                    attempt + 1, item_id, item_id in current, actual, expected_value,
                )
                try:
                    if float(str(actual)) == float(str(expected_value)):
                        _LOGGER.debug("Write confirmed: %s = %s", item_id, actual)
                        return
                except (TypeError, ValueError):
                    if str(actual) == str(expected_value):
                        _LOGGER.debug("Write confirmed: %s = %s", item_id, actual)
                        return
                _LOGGER.warning(
                    "Write not yet confirmed (attempt %d): %s = %s, expected %s",
                    attempt + 1, item_id, actual, expected_value,
                )
            except (RemoconConnectionError, RemoconDataError) as err:
                _LOGGER.debug(
                    "Confirmation read failed (attempt %d): %s", attempt + 1, err
                )
            time.sleep(1)
        raise RemoconDataError(
            f"Write to {item_id} could not be confirmed after {max_retries} attempts "
            f"(expected {expected_value})"
        )

    def _build_dhw_save_payload(
        self, items: dict[str, Any], item_id: str, new_value: Any
    ) -> dict[str, Any]:
        """Build the verified PlantDhw Save contract used by the web app."""
        missing = [
            required_id
            for required_id in DHW_WRITE_REQUIRED_ITEM_IDS
            if required_id not in items
        ]
        if missing:
            raise RemoconDataError(
                f"DHW write prerequisites are missing: {', '.join(missing)}"
            )
        if item_id not in items:
            raise RemoconDataError(
                f"DHW item is not available on this gateway: {item_id}"
            )

        write_item_ids = tuple(
            current_id for current_id in DHW_WRITE_ITEM_IDS if current_id in items
        )

        previous_items: list[dict[str, Any]] = []
        request_items: list[dict[str, Any]] = []
        for current_id in write_item_ids:
            source = items[current_id]
            previous_items.append({
                "id": current_id,
                "gatewayId": self._gateway_id,
                "value": source.get("value"),
                "zone": source.get("zone", 0),
                "kind": source.get("kind"),
                "unit": source.get("unit"),
                "min": source.get("min"),
                "max": source.get("max"),
                "step": source.get("step"),
                "decimals": source.get("decimals"),
                "options": source.get("options") or [],
                "optTexts": source.get("optTexts") or [],
                "readOnly": bool(source.get("readOnly")),
                "error": bool(source.get("error")),
                "invalid": bool(source.get("invalid")),
                "expiresOn": source.get("expiresOn"),
            })
            request_items.append({
                "itemId": current_id,
                "value": new_value if current_id == item_id else source.get("value"),
            })

        return {
            "requestItems": request_items,
            "prevDataItems": previous_items,
            "features": self._flat_features(),
        }

    @staticmethod
    def _build_save_payload(
        items: dict[str, Any],
        item_id: str,
        new_value: Any,
        write_id: str | None = None,
    ) -> dict[str, Any]:
        """Build a PlantDhw/PlantZone Save payload preserving sibling items.

        Constructs requestItems with the changed item and prevDataItems with
        all sibling items from the same group, as the R2 web app does.
        """
        target = items.get(item_id, {})
        if not isinstance(target, dict):
            target = {}

        # Build requestItems: the item being changed
        request_item = dict(target)
        request_item["value"] = new_value
        if write_id is not None:
            request_item["writeId"] = write_id

        # Build prevDataItems: all sibling items in the same group
        prev_items = []
        for iid, item in items.items():
            if not isinstance(item, dict):
                continue
            item_copy = dict(item)
            item_copy["value"] = item.get("value")
            prev_items.append(item_copy)

        return {
            "requestItems": [request_item],
            "prevDataItems": prev_items,
        }

    def _flat_save(
        self,
        section: str,
        items: dict[str, Any],
        item_id: str,
        new_value: Any,
        write_id: str | None = None,
    ) -> None:
        """POST to /R2/{section}/Save/{gw} with requestItems/prevDataItems."""
        if section == "PlantDhw":
            payload = self._build_dhw_save_payload(items, item_id, new_value)
        else:
            payload = self._build_save_payload(items, item_id, new_value, write_id)
        path = f"/R2/{section}/Save/{self._gateway_id}"
        response = self._request("POST", path, json=payload)
        if isinstance(response, dict) and not response.get("ok", True):
            raise RemoconDataError("Remocon-Net rejected the write request")

    def _validate_temperature(
        self, value: float, min_temp: float, max_temp: float, step: float, name: str
    ) -> float:
        """Validate a temperature value against min/max/step constraints."""
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise RemoconDataError(f"{name} must be a number, got {type(value).__name__}")
        value = float(value)
        if value < min_temp or value > max_temp:
            raise RemoconDataError(
                f"{name} {value} out of range [{min_temp}, {max_temp}]"
            )
        steps = round((value - min_temp) / step)
        if abs(value - (min_temp + steps * step)) > 1e-9:
            raise RemoconDataError(f"{name} must use increments of {step}")
        return round(value, 2)

    def set_dhw_comfort_temperature(self, value: float) -> None:
        """Set DHW comfort temperature (35-65°C, whole degrees)."""
        if not self._flat_api:
            self.set_dhw_temperature(comfort=value)
            return
        items = self._get_flat_items_cached()
        item = items.get("DhwTimeProgComfortTemp", {})
        min_t = float(item.get("min", 35)) if isinstance(item, dict) else 35.0
        max_t = float(item.get("max", 65)) if isinstance(item, dict) else 65.0
        step_t = float(item.get("step", 1)) if isinstance(item, dict) else 1.0

        validated = self._validate_temperature(value, min_t, max_t, step_t, "DHW comfort temperature")
        self._flat_save("PlantDhw", items, "DhwTimeProgComfortTemp", validated)
        # Confirm with uncached re-read
        self._confirm_write("DhwTimeProgComfortTemp", validated)

    def set_dhw_reduced_temperature(self, value: float) -> None:
        """Set DHW reduced (economy) temperature (30-55°C, device-reported step)."""
        if not self._flat_api:
            self.set_dhw_temperature(reduced=value)
            return
        items = self._get_flat_items_cached()
        item = items.get("DhwTimeProgEconomyTemp", {})
        min_t = float(item.get("min", 30)) if isinstance(item, dict) else 30.0
        max_t = float(item.get("max", 55)) if isinstance(item, dict) else 55.0
        step_t = float(item.get("step", 1)) if isinstance(item, dict) else 1.0

        validated = self._validate_temperature(value, min_t, max_t, step_t, "DHW reduced temperature")
        self._flat_save("PlantDhw", items, "DhwTimeProgEconomyTemp", validated)
        self._confirm_write("DhwTimeProgEconomyTemp", validated)

    def set_dhw_mode(self, mode: int) -> None:
        """Set DHW mode: 0=disabled, 1=timed, 2=continuous."""
        if mode not in (0, 1, 2):
            raise RemoconDataError(f"Invalid DHW mode: {mode}. Must be 0, 1, or 2.")
        if not self._flat_api:
            self._get_raw()
            self._require_legacy_write_api()
            path = f"/api/v2/remote/bsbPlantData/{self._gateway_id}/dhwMode"
            self._request("POST", path, json={"new": mode})
            return
        items = self._get_flat_items_cached()
        self._flat_save("PlantDhw", items, "DhwMode", mode)
        self._confirm_write("DhwMode", mode)

    def set_dhw_boost(self, enable: bool) -> None:
        """Enable or disable DHW boost (rapid heating)."""
        items = self._get_flat_items_cached()
        value = 1 if enable else 0
        self._flat_save("PlantDhw", items, "IsDhwBoost", value)
        self._confirm_write("IsDhwBoost", value)

    def set_zone_comfort_temperature(self, value: float) -> None:
        """Set zone comfort temperature."""
        if not self._flat_api:
            self.set_zone_temperatures(comfort=value)
            return
        self._set_flat_data_item(
            "ZoneComfortTemp",
            value,
            int(self._zone),
            temperature_name="Zone comfort temperature",
        )

    def set_zone_reduced_temperature(self, value: float) -> None:
        """Set zone reduced (economy) temperature."""
        if not self._flat_api:
            self.set_zone_temperatures(reduced=value)
            return
        zone = int(self._zone)
        current = self._get_v2_data_items(
            ["ZoneComfortTemp", "ZoneEconomyTemp"], zone
        )
        new_reduced = self._validate_temperature(
            value,
            float((current.get("ZoneEconomyTemp") or {}).get("min") or 5),
            float((current.get("ZoneEconomyTemp") or {}).get("max") or 25),
            float((current.get("ZoneEconomyTemp") or {}).get("step") or 0.5),
            "Zone reduced temperature",
        )
        comfort = (current.get("ZoneComfortTemp") or {}).get("value")
        if comfort is not None:
            try:
                if float(new_reduced) > float(comfort):
                    raise RemoconDataError(
                        f"Reduced ({new_reduced}) must not exceed comfort ({comfort})"
                    )
            except (TypeError, ValueError):
                pass
        item = current.get("ZoneEconomyTemp")
        if not isinstance(item, dict):
            raise RemoconDataError("ZoneEconomyTemp is not available on this gateway")
        self._set_v2_data_items([{
            "id": "ZoneEconomyTemp",
            "prevValue": item.get("value"),
            "value": new_reduced,
            "zone": zone,
        }])
        self._confirm_v2_write("ZoneEconomyTemp", new_reduced, zone)

    def set_zone_mode(self, mode: int) -> None:
        """Set zone mode: 0=off, 2=manual, 3=schedule (time program)."""
        if self._flat_api:
            if mode not in (0, 2, 3):
                raise RemoconDataError(f"Invalid zone mode for flat R2: {mode}. Must be 0, 2, or 3.")
            self._set_flat_data_item("ZoneMode", mode, int(self._zone))
            return
        # Legacy API path
        raw = self._get_raw()
        if not isinstance(raw, dict):
            raw = {}
        zone = raw.get("zoneData") or {}
        mode_info = zone.get("mode") or {}
        old_mode = mode_info.get("value", MODE_AUTOMATIC)

        path = (
            f"/api/v2/remote/bsbZones/{self._gateway_id}"
            f"/{self._zone}/mode?isCooling=false"
        )
        self._request("POST", path, json={"new": mode, "old": old_mode})

    def set_plant_mode(self, mode: int) -> None:
        """Set plant mode: 0=summer, 1=winter, 2=heating, 3=cooling, 5=off."""
        if mode not in (0, 1, 2, 3, 5):
            raise RemoconDataError(
                f"Invalid plant mode: {mode}. Must be 0, 1, 2, 3, or 5."
            )
        if not self._flat_api:
            # Legacy path: plant-level items also go through v2 dataItems.
            self._set_flat_data_item("PlantMode", mode, 0)
            return
        self._set_flat_data_item("PlantMode", mode, 0)

    def _get_advanced_settings(self) -> dict[str, Any]:
        """Read the advanced-settings items (IsQuite, QuietModeStart/End)."""
        path = f"/R2/PlantAdvancedSettings/Refresh/{self._gateway_id}"
        response = self._request(
            "POST",
            path,
            headers=AJAX_HEADERS,
            json={"features": self._flat_features()},
        )
        if not isinstance(response, dict) or not response.get("ok", True):
            raise RemoconDataError("Advanced settings endpoint returned invalid data")
        data = response.get("data", {}) if isinstance(response, dict) else {}
        items = data.get("dataItems", []) if isinstance(data, dict) else []
        return {
            str(item["id"]): item
            for item in items
            if isinstance(item, dict) and item.get("id") is not None
        }

    def set_quiet_mode(self, enable: bool) -> None:
        """Enable or disable quiet mode via PlantAdvancedSettings/Save.

        Matches the captured web-app request exactly: read the advanced
        settings, then POST features + requestItems + prevDataItems with
        AJAX headers. IsQuite, QuietModeStart and QuietModeEnd are always
        sent together.
        """
        value = 1 if enable else 0
        current = self._get_advanced_settings()
        missing = [item_id for item_id in QUIET_MODE_ITEM_IDS if item_id not in current]
        if missing:
            raise RemoconDataError(
                f"Quiet-mode prerequisites are missing: {', '.join(missing)}"
            )

        request_items = []
        prev_items = []
        for item_id in QUIET_MODE_ITEM_IDS:
            source = current[item_id]
            prev_items.append({
                "gatewayId": self._gateway_id,
                "zone": source.get("zone", 0),
                "id": item_id,
                "kind": source.get("kind"),
                "min": source.get("min"),
                "max": source.get("max"),
                "step": source.get("step"),
                "value": source.get("value"),
                "decimals": source.get("decimals"),
                "options": source.get("options") or [],
                "optTexts": source.get("optTexts") or [],
                "readOnly": bool(source.get("readOnly")),
                "error": bool(source.get("error")),
                "invalid": bool(source.get("invalid")),
                "expiresOn": source.get("expiresOn"),
                "unit": source.get("unit"),
            })
            request_items.append({
                "itemId": item_id,
                "value": value if item_id == "IsQuite" else source.get("value"),
            })

        path = f"/R2/PlantAdvancedSettings/Save/{self._gateway_id}"
        response = self._request(
            "POST",
            path,
            headers=AJAX_HEADERS,
            json={
                "features": self._flat_features(),
                "requestItems": request_items,
                "prevDataItems": prev_items,
            },
        )
        if isinstance(response, dict) and not response.get("ok", True):
            raise RemoconDataError("Remocon-Net rejected the quiet-mode write")
        self._confirm_write("IsQuite", value)

    def _confirm_write(self, item_id: str, expected_value: Any, max_retries: int = 3) -> None:
        """Confirm a write by re-reading the item with cache disabled.

        Uses useCache=False to bypass the server-side cache and get the
        actual current value from the gateway.
        """
        for attempt in range(max_retries):
            try:
                # Force uncached read
                response = self._request(
                    "POST",
                    f"/R2/PlantHome/GetData/{self._gateway_id}",
                    json={
                        "useCache": False,
                        "zone": int(self._zone),
                        "filter": {
                            "notEssentials": True,
                            "plant": True,
                            "zone": True,
                            "dhw": True,
                            "progId": 9,
                        },
                        "features": {
                            **FLAT_FEATURES_PAYLOAD,
                            "gatewayId": self._gateway_id,
                            "zones": [{
                                "num": int(self._zone), "name": "Zone",
                                "roomSens": False, "geofenceDeroga": True,
                                "virtInfo": None, "isHidden": False,
                            }],
                        },
                    },
                )
                if isinstance(response, dict):
                    data = response.get("data", {})
                    items_list = data.get("items", []) if isinstance(data, dict) else []
                    for item in items_list:
                        if isinstance(item, dict) and item.get("id") == item_id:
                            actual = item.get("value")
                            _LOGGER.debug(
                                "Flat confirmation attempt %d: %s actual=%s expected=%s",
                                attempt + 1, item_id, actual, expected_value,
                            )
                            # Compare loosely (int vs float, str vs int)
                            try:
                                if float(str(actual)) == float(str(expected_value)):
                                    _LOGGER.debug(
                                        "Write confirmed: %s = %s", item_id, actual
                                    )
                                    return
                            except (TypeError, ValueError):
                                if str(actual) == str(expected_value):
                                    _LOGGER.debug(
                                        "Write confirmed: %s = %s", item_id, actual
                                    )
                                    return
                            _LOGGER.warning(
                                "Write not yet confirmed (attempt %d): %s = %s, expected %s",
                                attempt + 1, item_id, actual, expected_value,
                            )
                            break
            except (RemoconConnectionError, RemoconDataError) as err:
                _LOGGER.debug("Confirmation read failed (attempt %d): %s", attempt + 1, err)
            # Small delay before retry
            import time
            time.sleep(1)

        raise RemoconDataError(
            f"Write to {item_id} could not be confirmed after {max_retries} attempts "
            f"(expected {expected_value})"
        )

    def reauth(self) -> None:
        """Force re-authentication."""
        self._session = None
        self.login()
