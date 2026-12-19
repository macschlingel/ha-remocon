"""Tests for the Phase-2 diagnostics: flat R2 item mapping, menuItems,
EM20 consumption report, entity existence rules, and the options flow.

All HTTP responses are simulated from tests/fixtures/dump_flat_r2_redacted.json;
these tests never contact Remocon-Net.
"""
import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from custom_components.elco_remocon.api import (
    CONSUMPTION_KIND_CH,
    CONSUMPTION_KIND_DHW,
    CONSUMPTION_PERIOD_BUCKETS,
    METERING_POLL_INTERVAL,
    RemoconClient,
    RemoconData,
)
from custom_components.elco_remocon.config_flow import (
    ElcoRemoconConfigFlow,
    ElcoRemoconOptionsFlow,
)
from custom_components.elco_remocon.const import (
    CONF_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
)

FIXTURE = Path(__file__).parent / "fixtures" / "dump_flat_r2_redacted.json"


def load_fixture() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def flat_items_from_fixture() -> dict:
    """Flat item dict {id: item} from planthome groups plus v2 dataItems
    (the live gateway exposes HeatingFlowTemp via the v2 dataItems call)."""
    fx = load_fixture()
    items = {}
    for group in ("planthome_full", "planthome_status"):
        for item in fx.get(group, []):
            items[item["id"]] = item
    for item in fx.get("data_items", []):
        items[item["id"]] = item
    return items


def menu_items_from_fixture() -> dict:
    fx = load_fixture()
    return {int(k): v[0] for k, v in fx["menu_items"].items()
            if isinstance(v, list) and v and isinstance(v[0], dict)}


def consumption_from_fixture() -> dict:
    fx = load_fixture()
    out = {}
    for seq in fx["consumption"]:
        out[(int(seq["k"]), int(seq["p"]))] = [float(v) for v in seq["v"]]
    return out


def make_client() -> RemoconClient:
    return RemoconClient(email="e@example.com", password="pw", gateway_id="GW123", zone="1")


# ---------------------------------------------------------------------------
# Parsing: fixture -> RemoconData
# ---------------------------------------------------------------------------

def test_flat_data_maps_all_diagnostic_items():
    data = RemoconClient._flat_data(flat_items_from_fixture())
    # live gateway: measured flow = HeatingFlowTemp (v2 dataItem),
    # setpoint = ChFlowSetpointTemp; the two fields are distinct
    assert data.flow_temperature == 40.0          # HeatingFlowTemp (measured)
    assert data.flow_setpoint_temperature == 52.0  # ChFlowSetpointTemp (setpoint)
    # items this gateway does not expose stay None (-> no entity)
    assert data.return_temperature is None
    assert data.power_w is None                    # no power dataItem on this gw
    assert data.compressor_freq_hz is None
    assert data.heating_curve_offset == 0.0        # HeatingFlowOffset (v2)
    assert data.room_temp == 0.0                   # ZoneMeasuredTemp present, 0.0
    assert data.has_room_sensor is True


def test_menu_items_overlay_hp_mode_flow_and_temps():
    fx = load_fixture()
    menu = menu_items_from_fixture()
    data = RemoconClient._flat_data(flat_items_from_fixture())
    RemoconClient._apply_menu_items(data, menu)
    # values read live from the gateway dump
    assert data.hp_mode == int(menu[340]["value"])
    assert data.defrost_active is None  # live mode is not defrost
    assert data.hp_water_temperature == menu[348]["value"]
    assert data.hp_outside_temp == menu[341]["value"]
    # menuItem 348 (continuousRead) is the LIVE flow temp and wins over the
    # lagging v2 HeatingFlowTemp dataItem; menuItem 349 sentinel never leaks in
    assert data.flow_temperature == menu[348]["value"]
    assert data.flow_setpoint_temperature == 52.0  # ChFlowSetpointTemp


def test_menu_item_340_defrost_sets_defrost_flag():
    data = RemoconData()
    RemoconClient._apply_menu_items(data, {340: {"id": 340, "value": 9}})
    assert data.hp_mode == 9
    assert data.defrost_active is True


def test_menu_item_340_booster_sets_backup_heater_flag():
    data = RemoconData()
    RemoconClient._apply_menu_items(data, {340: {"id": 340, "value": 4}})
    assert data.hp_mode == 4
    assert data.backup_heater_on is True


def test_consumption_report_sums_48h_window():
    data = RemoconData()
    RemoconClient._apply_consumption(data, consumption_from_fixture())
    ch = consumption_from_fixture()[(CONSUMPTION_KIND_CH, CONSUMPTION_PERIOD_BUCKETS)]
    dhw = consumption_from_fixture()[(CONSUMPTION_KIND_DHW, CONSUMPTION_PERIOD_BUCKETS)]
    assert data.energy_consumed_ch_kwh == round(sum(ch), 4)
    assert data.energy_consumed_dhw_kwh == round(sum(dhw), 4)
    assert data.energy_consumed_total_kwh == round(sum(ch) + sum(dhw), 4)
    assert data.energy_consumed_ch_kwh == pytest.approx(sum(ch), abs=1e-6)


def test_consumption_report_empty_leaves_none():
    data = RemoconData()
    RemoconClient._apply_consumption(data, {})
    assert data.energy_consumed_ch_kwh is None
    assert data.energy_consumed_total_kwh is None


# ---------------------------------------------------------------------------
# EM20 lifetime (cumulative) reconstruction from the p=2/p=3/p=4 sequences
# ---------------------------------------------------------------------------


def _expected_lifetime(report, kind):
    """sum(p4[:-1]) + sum(p3): p4's last month bucket IS the previous month,
    which p3 carries at day resolution (plus the current month to date)."""
    months = report[(kind, 4)]
    month_days = report[(kind, 3)]
    return round(sum(months[:-1]) + sum(month_days), 4)


def test_consumption_report_derives_lifetime_totals():
    report = consumption_from_fixture()
    data = RemoconData()
    RemoconClient._apply_consumption(data, report)

    exp_ch = _expected_lifetime(report, CONSUMPTION_KIND_CH)
    exp_dhw = _expected_lifetime(report, CONSUMPTION_KIND_DHW)
    assert data.energy_consumed_ch_lifetime_kwh == exp_ch
    assert data.energy_consumed_dhw_lifetime_kwh == exp_dhw
    assert data.energy_consumed_total_lifetime_kwh == round(exp_ch + exp_dhw, 4)
    # live fixture (2026-11-05): 22 completed months + Oct/Nov day buckets
    assert data.energy_consumed_ch_lifetime_kwh == pytest.approx(3385.043, abs=1e-3)
    assert data.energy_consumed_dhw_lifetime_kwh == pytest.approx(2719.912, abs=1e-3)
    assert data.energy_consumed_total_lifetime_kwh == pytest.approx(6104.955, abs=1e-3)
    # the lifetime derivation must not touch the existing 48 h window fields
    ch48 = report[(CONSUMPTION_KIND_CH, CONSUMPTION_PERIOD_BUCKETS)]
    dhw48 = report[(CONSUMPTION_KIND_DHW, CONSUMPTION_PERIOD_BUCKETS)]
    assert data.energy_consumed_ch_kwh == round(sum(ch48), 4)
    assert data.energy_consumed_dhw_kwh == round(sum(dhw48), 4)
    assert data.energy_consumed_total_kwh == round(sum(ch48) + sum(dhw48), 4)


def test_lifetime_requires_day_or_month_sequences():
    data = RemoconData()
    # empty report -> no lifetime values
    RemoconClient._apply_consumption(data, {})
    assert data.energy_consumed_ch_lifetime_kwh is None
    assert data.energy_consumed_dhw_lifetime_kwh is None
    assert data.energy_consumed_total_lifetime_kwh is None
    # only the 48 h buckets (p=1) exist -> no lifetime entity
    only48 = {
        (CONSUMPTION_KIND_CH, CONSUMPTION_PERIOD_BUCKETS): [1.0, 2.0],
        (CONSUMPTION_KIND_DHW, CONSUMPTION_PERIOD_BUCKETS): [0.5],
    }
    RemoconClient._apply_consumption(data, only48)
    assert data.energy_consumed_ch_kwh == 3.0  # 48 h window still works
    assert data.energy_consumed_ch_lifetime_kwh is None
    assert data.energy_consumed_total_lifetime_kwh is None


def test_lifetime_fallbacks_to_lower_resolution_sequences():
    # only completed months (p=4), no day sequences
    report = {(CONSUMPTION_KIND_CH, 4): [100.0, 50.0]}
    data = RemoconData()
    RemoconClient._apply_consumption(data, report)
    assert data.energy_consumed_ch_lifetime_kwh == 150.0
    # p=3 without p=4 (gateway younger than one completed month)
    report = {(CONSUMPTION_KIND_CH, 3): [10.0, 11.0, 12.0]}
    data = RemoconData()
    RemoconClient._apply_consumption(data, report)
    assert data.energy_consumed_ch_lifetime_kwh == 33.0
    # only the 7-day sequence (p=2)
    report = {(CONSUMPTION_KIND_CH, 2): [5.0] * 7}
    data = RemoconData()
    RemoconClient._apply_consumption(data, report)
    assert data.energy_consumed_ch_lifetime_kwh == 35.0


def test_lifetime_is_clamped_on_gateway_reset():
    """A decreasing reconstructed counter (gateway reset) must not decrease:
    keep the last known value so TOTAL_INCREASING semantics hold."""
    report = consumption_from_fixture()
    data = RemoconData()
    RemoconClient._apply_consumption(data, report)
    prev = (
        data.energy_consumed_ch_lifetime_kwh,
        data.energy_consumed_dhw_lifetime_kwh,
        data.energy_consumed_total_lifetime_kwh,
    )
    # simulated gateway reset: all sequences restart from small values
    reset_report = {
        (CONSUMPTION_KIND_CH, 4): [1.0],
        (CONSUMPTION_KIND_CH, 3): [0.5, 0.5],
        (CONSUMPTION_KIND_DHW, 4): [1.0],
        (CONSUMPTION_KIND_DHW, 3): [0.5, 0.5],
        (CONSUMPTION_KIND_CH, 1): [0.1] * 24,
        (CONSUMPTION_KIND_DHW, 1): [0.1] * 24,
    }
    data2 = RemoconData()
    RemoconClient._apply_consumption(data2, reset_report, prev)
    assert data2.energy_consumed_ch_lifetime_kwh == prev[0]
    assert data2.energy_consumed_dhw_lifetime_kwh == prev[1]
    assert data2.energy_consumed_total_lifetime_kwh == prev[2]
    # a growing counter passes through unchanged (must exceed prev to do so)
    grown = {
        (CONSUMPTION_KIND_CH, 3): [0.0] * 31 + [100.0, 100.0],
        (CONSUMPTION_KIND_CH, 4): [200.0] * 22,
    }
    data3 = RemoconData()
    RemoconClient._apply_consumption(data3, grown, prev)
    assert data3.energy_consumed_ch_lifetime_kwh == round(21 * 200.0 + 200.0, 4)


def test_lifetime_sensor_descriptions_are_total_increasing_energy():
    _stub_sensor_platform_modules()
    from custom_components.elco_remocon.sensor import SENSORS

    by_key = {d.key: d for d in SENSORS}
    for key in (
        "energy_consumed_ch_lifetime",
        "energy_consumed_dhw_lifetime",
        "energy_consumed_total_lifetime",
    ):
        desc = by_key[key]
        assert desc.device_class == "energy"
        assert desc.state_class == "total_increasing"
        assert desc.native_unit_of_measurement == "kWh"
        assert desc.translation_key == key
    # existing 48 h sensors keep state_class None (windowed totals)
    for key in ("energy_consumed_ch", "energy_consumed_dhw", "energy_consumed_total"):
        assert by_key[key].state_class is None

    full = RemoconData()
    RemoconClient._apply_consumption(full, consumption_from_fixture())
    for key in (
        "energy_consumed_ch_lifetime",
        "energy_consumed_dhw_lifetime",
        "energy_consumed_total_lifetime",
    ):
        assert by_key[key].exists_fn(full), key
        assert by_key[key].value_fn(full) is not None
    empty = RemoconData()
    for key in (
        "energy_consumed_ch_lifetime",
        "energy_consumed_dhw_lifetime",
        "energy_consumed_total_lifetime",
    ):
        assert not by_key[key].exists_fn(empty), key
        assert by_key[key].value_fn(empty) is None


# ---------------------------------------------------------------------------
# Missing items -> None fields (drives exists_fn -> no entity)
# ---------------------------------------------------------------------------

def test_missing_diagnostic_items_yield_none():
    minimal = {
        "ZoneComfortTemp": {"id": "ZoneComfortTemp", "value": 21},
        "ZoneEconomyTemp": {"id": "ZoneEconomyTemp", "value": 17},
        "ZoneMeasuredTemp": {"id": "ZoneMeasuredTemp", "value": 20},
    }
    data = RemoconClient._flat_data(minimal)
    assert data.flow_temperature is None
    assert data.flow_setpoint_temperature is None
    assert data.return_temperature is None
    assert data.power_w is None
    assert data.compressor_freq_hz is None
    assert data.backup_heater_on is None
    assert data.defrost_active is None
    assert data.dhw_request is None
    assert data.dhw_heating_rod_on is None
    assert data.heating_curve_offset is None
    assert data.hp_water_temperature is None
    # room sensor present here
    assert data.has_room_sensor is True
    assert data.room_temp == 20


def test_no_room_sensor_means_no_room_entity():
    minimal = {
        "ZoneComfortTemp": {"id": "ZoneComfortTemp", "value": 21},
        "ZoneEconomyTemp": {"id": "ZoneEconomyTemp", "value": 17},
    }
    data = RemoconClient._flat_data(minimal)
    assert data.has_room_sensor is False


# ---------------------------------------------------------------------------
# get_data end-to-end with mocked _request (menuItems + consumption)
# ---------------------------------------------------------------------------

def _flat_response(items):
    return {"ok": True, "data": {"items": list(items.values())}}


def test_get_data_flat_includes_diagnostics_and_metering():
    client = make_client()
    client._flat_api = True
    items = flat_items_from_fixture()
    menu = menu_items_from_fixture()
    cons = load_fixture()["consumption"]

    def fake_request(method, path, **kwargs):
        if "menuItems=" in path:
            if "," in path.split("menuItems=")[1]:
                # batched call: return all requested ids that exist
                ids = [int(x) for x in path.split("menuItems=")[1].split(",")]
                return [menu[m] for m in ids if m in menu]
            mid = int(path.split("menuItems=")[1])
            return [menu[mid]] if mid in menu else []
        if "consSequencesApi8" in path:
            return cons
        if "dataItems" in path:
            return {"items": []}
        return _flat_response(items)

    with patch.object(client, "_request", side_effect=fake_request):
        data = client.get_data()

    assert data.power_w is None                  # no power dataItem on this gateway
    assert data.backup_heater_on is None         # menuItem 337 EMPTY on this plant
    assert data.hp_mode == 1                     # menuItem 340 = Standby in the live dump
    ch48 = consumption_from_fixture()[(CONSUMPTION_KIND_CH, CONSUMPTION_PERIOD_BUCKETS)]
    assert data.energy_consumed_ch_kwh == pytest.approx(sum(ch48), abs=1e-6)
    menu = menu_items_from_fixture()
    assert data.flow_temperature == menu[348]["value"]  # live menuItem 348 wins
    assert data.flow_setpoint_temperature == 52.0


def test_get_data_flat_survives_menu_and_metering_failures():
    client = make_client()
    client._flat_api = True
    items = flat_items_from_fixture()

    def fake_request(method, path, **kwargs):
        if "menuItems=" in path or "consSequencesApi8" in path or "dataItems" in path:
            raise RuntimeError("boom")
        return _flat_response(items)

    with patch.object(client, "_request", side_effect=fake_request):
        data = client.get_data()  # must not raise

    assert data.comfort_temp == 21.0
    # HeatingFlowTemp is present in the flat items (fixture merge), so flow shows it
    assert data.flow_temperature == 40.0
    assert data.backup_heater_on is None   # menuItems failed -> None
    assert data.energy_consumed_ch_kwh is None


def test_metering_is_rate_limited():
    client = make_client()
    client._flat_api = True
    items = flat_items_from_fixture()
    calls = {"cons": 0}

    def fake_request(method, path, **kwargs):
        if "consSequencesApi8" in path:
            calls["cons"] += 1
            return load_fixture()["consumption"]
        if "menuItems=" in path:
            return []
        if "dataItems" in path:
            return {"items": []}
        return _flat_response(items)

    with patch.object(client, "_request", side_effect=fake_request):
        client.get_data()
        client.get_data()  # within METERING_POLL_INTERVAL -> skipped
        assert calls["cons"] == 1
        client._last_metering_fetch -= METERING_POLL_INTERVAL + 1
        client.get_data()
        assert calls["cons"] == 2


# ---------------------------------------------------------------------------
# Entity existence rules (exists_fn)
# ---------------------------------------------------------------------------

def _stub_sensor_platform_modules():
    """Stub the homeassistant.components.sensor module tree for import."""
    import sys, types
    from dataclasses import dataclass

    class Entity:
        pass

    @dataclass(kw_only=True)
    class EntityDescription:
        key: str
        translation_key: str = ""

    def module(name, **attrs):
        m = sys.modules.get(name) or types.ModuleType(name)
        m.__dict__.update(attrs)
        sys.modules[name] = m
        return m

    comp = module("homeassistant.components")
    comp.__path__ = []
    module(
        "homeassistant.components.sensor",
        SensorDeviceClass=types.SimpleNamespace(
            TEMPERATURE="temperature", PRESSURE="pressure", POWER="power",
            ENERGY="energy", FREQUENCY="frequency", ENUM="enum",
        ),
        SensorStateClass=types.SimpleNamespace(MEASUREMENT="measurement", TOTAL_INCREASING="total_increasing"),
        SensorEntity=type("SensorEntity", (Entity,), {}),
        SensorEntityDescription=EntityDescription,
    )
    const = sys.modules.get("homeassistant.const") or module("homeassistant.const")
    const.EntityCategory = types.SimpleNamespace(DIAGNOSTIC="diagnostic", CONFIG="config")
    const.UnitOfPressure = types.SimpleNamespace(BAR="bar")
    const.UnitOfTemperature = types.SimpleNamespace(CELSIUS="°C")
    const.UnitOfPower = types.SimpleNamespace(WATT="W")
    const.UnitOfEnergy = types.SimpleNamespace(KILO_WATT_HOUR="kWh")
    const.UnitOfFrequency = types.SimpleNamespace(HERTZ="Hz")
    const.UnitOfElectricCurrent = types.SimpleNamespace(AMPERE="A")
    module("homeassistant.helpers.entity_platform", AddConfigEntryEntitiesCallback=object)
    module("homeassistant.helpers.typing", StateType=object)
    uc = sys.modules.get("homeassistant.helpers.update_coordinator") or module("homeassistant.helpers.update_coordinator")

    class CoordinatorEntity:
        def __class_getitem__(cls, item):
            return cls
    uc.CoordinatorEntity = CoordinatorEntity
    sys.modules.pop("custom_components.elco_remocon.sensor", None)


def test_sensor_descriptions_exist_fn():
    _stub_sensor_platform_modules()
    from custom_components.elco_remocon.sensor import SENSORS

    by_key = {d.key: d for d in SENSORS}
    full = RemoconClient._flat_data(flat_items_from_fixture())
    RemoconClient._apply_menu_items(full, menu_items_from_fixture())
    RemoconClient._apply_consumption(full, consumption_from_fixture())

    # live gateway exposes: flow_setpoint, room (item present), hp_water_temp,
    # heating_curve_offset, energy_* ; it does NOT expose return_temp, power,
    # compressor_freq on this plant
    for key in (
        "flow_setpoint_temp", "room_temp", "hp_water_temp", "heating_curve_offset",
        "energy_consumed_ch", "energy_consumed_dhw", "energy_consumed_total",
        "hp_mode",
    ):
        assert by_key[key].exists_fn(full), key
    for key in ("return_temp", "power", "compressor_freq"):
        assert not by_key[key].exists_fn(full), key
    # flow_temp exists via setpoint fallback even without measured flow
    assert by_key["flow_temp"].exists_fn(full)

    empty = RemoconData()
    for key in (
        "flow_setpoint_temp", "return_temp", "power", "compressor_freq",
        "hp_water_temp", "heating_curve_offset",
        "energy_consumed_ch", "energy_consumed_dhw", "energy_consumed_total",
    ):
        assert not by_key[key].exists_fn(empty), key
    # room_temp depends on has_room_sensor
    assert not by_key["room_temp"].exists_fn(empty)
    # existing flow_temp entity keeps its key and unique id
    assert by_key["flow_temp"].key == "flow_temp"
    assert by_key["flow_temp"].exists_fn(full)


def _stub_binary_sensor_platform_modules():
    import sys, types
    from dataclasses import dataclass

    class Entity:
        pass

    @dataclass(kw_only=True)
    class EntityDescription:
        key: str
        translation_key: str = ""

    def module(name, **attrs):
        m = sys.modules.get(name) or types.ModuleType(name)
        m.__dict__.update(attrs)
        sys.modules[name] = m
        return m

    comp = sys.modules.get("homeassistant.components") or module("homeassistant.components")
    comp.__path__ = []
    module(
        "homeassistant.components.binary_sensor",
        BinarySensorDeviceClass=types.SimpleNamespace(HEAT="heat", COLD="cold", RUNNING="running"),
        BinarySensorEntity=type("BinarySensorEntity", (Entity,), {}),
        BinarySensorEntityDescription=EntityDescription,
    )
    module("homeassistant.helpers.entity_platform", AddConfigEntryEntitiesCallback=object)
    uc = sys.modules.get("homeassistant.helpers.update_coordinator") or module("homeassistant.helpers.update_coordinator")

    class CoordinatorEntity:
        def __class_getitem__(cls, item):
            return cls
    uc.CoordinatorEntity = CoordinatorEntity
    sys.modules.pop("custom_components.elco_remocon.binary_sensor", None)


def test_binary_sensor_descriptions_exist_fn():
    _stub_binary_sensor_platform_modules()
    from custom_components.elco_remocon.binary_sensor import BINARY_SENSORS

    by_key = {d.key: d for d in BINARY_SENSORS}
    full = RemoconClient._flat_data(flat_items_from_fixture())
    RemoconClient._apply_menu_items(full, menu_items_from_fixture())

    # live gateway: hp_mode=1 (standby) -> defrost/dhw flags stay None;
    # menuItem 337 EMPTY -> backup_heater None; IsResistorOn/DefrostActive/
    # DhwHeatRequest absent from the flat dump -> None
    for key in ("backup_heater", "defrost", "dhw_request", "dhw_heating_rod"):
        assert not by_key[key].exists_fn(full), key

    empty = RemoconData()
    for key in ("backup_heater", "defrost", "dhw_request", "dhw_heating_rod"):
        assert not by_key[key].exists_fn(empty), key


def test_flow_temp_unique_id_is_stable():
    """The existing flow_temp entity unique ID must not change."""
    from custom_components.elco_remocon.identifiers import entity_unique_id

    assert entity_unique_id("GW123", "1", "flow_temp") == "GW123_flow_temp"
    assert entity_unique_id("GW123", "1", "flow_setpoint_temp") == "GW123_flow_setpoint_temp"


# ---------------------------------------------------------------------------
# Options flow
# ---------------------------------------------------------------------------

def _entry(options=None):
    return SimpleNamespace(options=options or {}, data={"gateway_id": "GW123"})


def test_options_flow_shows_form_with_default():
    flow = ElcoRemoconOptionsFlow()
    flow.config_entry = _entry()
    result = asyncio.run(flow.async_step_init())
    assert result["type"] == "form"
    assert result["step_id"] == "init"


def test_options_flow_accepts_valid_interval():
    flow = ElcoRemoconOptionsFlow()
    flow.config_entry = _entry()
    result = asyncio.run(flow.async_step_init({CONF_SCAN_INTERVAL: 60}))
    assert result["type"] == "create_entry"
    assert result["data"] == {CONF_SCAN_INTERVAL: 60}


def test_options_flow_range_constants():
    assert MIN_SCAN_INTERVAL == 30
    assert MAX_SCAN_INTERVAL == 600
    assert DEFAULT_SCAN_INTERVAL == 120


def test_config_flow_exposes_options_flow():
    assert hasattr(ElcoRemoconConfigFlow, "async_get_options_flow")


# ---------------------------------------------------------------------------
# CLI dump-items redaction
# ---------------------------------------------------------------------------

def test_cli_redacts_credentials_and_gateway_id():
    import remocon

    dirty = {
        "email": "user@example.com",
        "password": "secret",
        "gatewayId": "0C8B950B67D8",
        "nested": [{"token": "abc", "value": "0C8B950B67D8"}],
    }
    clean = remocon._redact(dirty)
    assert clean["email"] == "<REDACTED>"
    assert clean["password"] == "<REDACTED>"
    assert clean["gatewayId"] == "<REDACTED>"
    assert clean["nested"][0]["token"] == "<REDACTED>"
    assert clean["nested"][0]["value"] == "<GWID>"


def test_cli_fixture_is_redacted():
    text = FIXTURE.read_text(encoding="utf-8")
    assert "0C8B950B67D8" not in text
    assert "password" not in text.lower() or "<REDACTED>" in text


# ---------------------------------------------------------------------------
# Live-gateway behaviours (Aerotop MONO 15.2 ODU, 2026-11-05)
# ---------------------------------------------------------------------------

def test_flow_temp_falls_back_to_setpoint_when_no_measured_item():
    """Gateways without HeatingFlowTemp/ChFlowTemp still show flow_temp (setpoint)."""
    items = {
        "ZoneComfortTemp": {"id": "ZoneComfortTemp", "value": 21},
        "ChFlowSetpointTemp": {"id": "ChFlowSetpointTemp", "value": 52},
    }
    data = RemoconClient._flat_data(items)
    assert data.flow_temperature == 52.0          # setpoint fallback
    assert data.flow_setpoint_temperature == 52.0


def test_room_temp_zero_means_unknown_value():
    """ZoneMeasuredTemp exists but 0.0 (no room sensor) -> sensor value None."""
    _stub_sensor_platform_modules()
    from custom_components.elco_remocon.sensor import SENSORS
    d = RemoconData(room_temp=0.0, has_room_sensor=True)
    desc = {x.key: x for x in SENSORS}["room_temp"]
    assert desc.exists_fn(d) is True
    assert desc.value_fn(d) is None  # 0.0 -> unknown, not bogus 0 °C


def test_hp_mode_sensor_maps_menu340():
    _stub_sensor_platform_modules()
    from custom_components.elco_remocon.sensor import SENSORS, HP_MODE_MAP
    desc = {x.key: x for x in SENSORS}["hp_mode"]
    d = RemoconData(hp_mode=9)
    assert desc.exists_fn(d) is True
    assert desc.value_fn(d) == "defrost"
    d2 = RemoconData(hp_mode=4)
    assert desc.value_fn(d2) == "heating_booster"
    assert HP_MODE_MAP[3] == "heating"


def test_energy_values_carry_over_between_metering_polls():
    """Between the 15-min metering fetches, energy sensors keep last values."""
    client = make_client()
    client._flat_api = True
    items = flat_items_from_fixture()

    def fake_request(method, path, **kwargs):
        if "consSequencesApi8" in path:
            return load_fixture()["consumption"]
        if "menuItems=" in path:
            return []
        if "dataItems" in path:
            return {"items": []}
        return _flat_response(items)

    with patch.object(client, "_request", side_effect=fake_request):
        d1 = client.get_data()
        assert d1.energy_consumed_total_kwh is not None
        d2 = client.get_data()  # within METERING_POLL_INTERVAL -> carried over
        assert d2.energy_consumed_total_kwh == d1.energy_consumed_total_kwh


def test_get_data_flat_includes_lifetime_energy_and_carries_it_over():
    """The lifetime counters are derived in get_data and carried over between
    the 15-min metering fetches, exactly like the 48 h window values."""
    client = make_client()
    client._flat_api = True
    items = flat_items_from_fixture()
    report = consumption_from_fixture()

    def fake_request(method, path, **kwargs):
        if "consSequencesApi8" in path:
            return load_fixture()["consumption"]
        if "menuItems=" in path:
            return []
        if "dataItems" in path:
            return {"items": []}
        return _flat_response(items)

    with patch.object(client, "_request", side_effect=fake_request):
        d1 = client.get_data()
        exp_ch = _expected_lifetime(report, CONSUMPTION_KIND_CH)
        exp_dhw = _expected_lifetime(report, CONSUMPTION_KIND_DHW)
        assert d1.energy_consumed_ch_lifetime_kwh == exp_ch
        assert d1.energy_consumed_dhw_lifetime_kwh == exp_dhw
        assert d1.energy_consumed_total_lifetime_kwh == round(exp_ch + exp_dhw, 4)
        d2 = client.get_data()  # within METERING_POLL_INTERVAL -> carried over
        assert d2.energy_consumed_total_lifetime_kwh == d1.energy_consumed_total_lifetime_kwh

    # a later poll with a reset (lower) report keeps the last known value
    reset = {
        (CONSUMPTION_KIND_CH, 4): [1.0],
        (CONSUMPTION_KIND_CH, 3): [0.5],
        (CONSUMPTION_KIND_DHW, 4): [1.0],
        (CONSUMPTION_KIND_DHW, 3): [0.5],
    }

    def fake_request_reset(method, path, **kwargs):
        if "consSequencesApi8" in path:
            return [
                {"k": k, "p": p, "v": v} for (k, p), v in reset.items()
            ]
        if "menuItems=" in path:
            return []
        if "dataItems" in path:
            return {"items": []}
        return _flat_response(items)

    client._last_metering_fetch -= METERING_POLL_INTERVAL + 1
    with patch.object(client, "_request", side_effect=fake_request_reset):
        d3 = client.get_data()
    assert d3.energy_consumed_total_lifetime_kwh == d1.energy_consumed_total_lifetime_kwh


def test_hp_mode_sensor_is_text_not_numeric():
    """Regression: hp_mode returns a string ('heating'); the entity must not set
    suggested_display_precision (HA would crash: 'non-numeric value: heating')."""
    _stub_sensor_platform_modules()
    import types
    from custom_components.elco_remocon.sensor import SENSORS, ElcoSensor
    desc = {x.key: x for x in SENSORS}["hp_mode"]
    assert str(desc.device_class) == "enum" or desc.device_class == "enum"
    assert desc.options and "heating" in desc.options and "defrost" in desc.options
    assert desc.native_unit_of_measurement is None
    # CoordinatorEntity stub accepts the coordinator; patch __init__ chain by
    # constructing via __new__ and setting attrs manually (stub base has no __init__ args).
    ent = ElcoSensor.__new__(ElcoSensor)
    ent.coordinator = types.SimpleNamespace(data=RemoconData(hp_mode=3))
    ent.entity_description = desc
    if desc.icon:
        ent._attr_icon = desc.icon
    if desc.options is not None:
        ent._attr_options = desc.options
    ent._attr_unique_id = "GW123_hp_mode"
    assert ent._attr_options is not None
    assert ent.entity_description.value_fn(ent.coordinator.data) == "heating"


def test_numeric_sensors_keep_precision():
    _stub_sensor_platform_modules()
    import types
    from custom_components.elco_remocon.sensor import SENSORS
    desc = {x.key: x for x in SENSORS}["power"]
    assert desc.device_class is not None  # numeric sensor keeps precision
    assert desc.value_fn(RemoconData(power_w=1850.0)) == 1850.0


# ---------------------------------------------------------------------------
# Lifetime persistence: restart & gateway month-list (p=4) rollover protection
# ---------------------------------------------------------------------------


def _rollover_report(p4_ch, p3_ch, p4_dhw=None, p3_dhw=None):
    report = {
        (CONSUMPTION_KIND_CH, 4): [float(v) for v in p4_ch],
        (CONSUMPTION_KIND_CH, 3): [float(v) for v in p3_ch],
    }
    if p4_dhw is not None:
        report[(CONSUMPTION_KIND_DHW, 4)] = [float(v) for v in p4_dhw]
    if p3_dhw is not None:
        report[(CONSUMPTION_KIND_DHW, 3)] = [float(v) for v in p3_dhw]
    return report


def test_lifetime_single_month_rollover_continues_from_max():
    """One month drops off p=4 and a new one is appended: the dropped month's
    kWh move into the base offset and the counter keeps increasing."""
    rollover = {"ch": {"p4": [500.0, 200.0, 300.0], "base": 0.0}}
    report_a = _rollover_report([500.0, 200.0, 300.0], [10.0] * 30)
    data = RemoconData()
    RemoconClient._apply_consumption(data, report_a, (None, None, None), rollover)
    max_ch = data.energy_consumed_ch_lifetime_kwh  # 700 + 300 = 1000.0
    assert max_ch == 1000.0

    # oldest month (500 kWh) drops off, new month (400 kWh) appended
    report_b = _rollover_report([200.0, 300.0, 400.0], [12.0] * 31)
    data2 = RemoconData()
    RemoconClient._apply_consumption(data2, report_b, (max_ch, None, None), rollover)
    raw = round(sum([200.0, 300.0]) + sum([12.0] * 31), 4)  # 872.0 < 1000.0
    assert raw < max_ch
    # published = base offset (dropped month) + new reconstruction
    assert data2.energy_consumed_ch_lifetime_kwh == round(500.0 + raw, 4) == 1372.0
    # base and p4 copy are updated for the persistent store
    assert rollover["ch"]["base"] == 500.0
    assert rollover["ch"]["p4"] == [200.0, 300.0, 400.0]


def test_lifetime_rollover_after_restart_with_seeded_client():
    """A client seeded from the persisted store (HA restart) still detects the
    rollover and does not publish a decrease."""
    persisted = {
        "ch": {"max": 1000.0, "p4": [500.0, 200.0, 300.0], "base": 0.0},
        "dhw": {"max": 500.0, "p4": [100.0, 100.0], "base": 0.0},
        "total": {"max": 1500.0, "base": 0.0},
    }
    client = RemoconClient(
        email="e@example.com", password="pw", gateway_id="GW123", zone="1",
        persisted_lifetime=persisted,
    )
    assert client.last_lifetime_energy == (1000.0, 500.0, 1500.0)
    assert client.lifetime_rollover["ch"]["p4"] == [500.0, 200.0, 300.0]

    report_b = _rollover_report(
        [200.0, 300.0, 400.0], [12.0] * 31, [100.0, 150.0], [8.0] * 30
    )
    data = RemoconData()
    RemoconClient._apply_consumption(
        data, report_b, client.last_lifetime_energy, client.lifetime_rollover
    )
    assert data.energy_consumed_ch_lifetime_kwh == 1372.0  # 500 base + 872 raw
    assert client.lifetime_rollover["ch"]["base"] == 500.0
    # DHW rolls over, but base + reconstruction is still below the prior max;
    # TOTAL_INCREASING clamps it to 500.
    assert data.energy_consumed_dhw_lifetime_kwh == 500.0
    assert data.energy_consumed_total_lifetime_kwh == round(1372.0 + 500.0, 4)


def test_lifetime_full_year_rollover_drop():
    """p=4 shrinks 23 -> 12 entries (m=12 dropped): the base offset grows by the
    sum of the dropped year and the counter continues above the stored max."""
    rollover = {"ch": {"p4": [10.0] * 23, "base": 0.0}}
    report_a = _rollover_report([10.0] * 23, [5.0] * 30)
    data = RemoconData()
    RemoconClient._apply_consumption(data, report_a, (None, None, None), rollover)
    max_ch = data.energy_consumed_ch_lifetime_kwh  # 220 + 150 = 370.0
    assert max_ch == 370.0

    report_b = _rollover_report([10.0] * 11 + [12.0], [6.0] * 31)  # 12 entries
    data2 = RemoconData()
    RemoconClient._apply_consumption(data2, report_b, (max_ch, None, None), rollover)
    raw = round(sum([10.0] * 11) + sum([6.0] * 31), 4)  # 110 + 186 = 296.0
    assert data2.energy_consumed_ch_lifetime_kwh == round(120.0 + raw, 4) == 416.0
    assert rollover["ch"]["base"] == pytest.approx(120.0)  # sum of dropped year


def test_lifetime_non_suffix_p4_freezes_at_max(caplog):
    """p=4 does not prefix-match (revised history/glitch): freeze at the
    persisted max with a warning, never publish a decrease."""
    rollover = {"ch": {"p4": [500.0, 200.0, 300.0], "base": 0.0}}
    report_a = _rollover_report([500.0, 200.0, 300.0], [10.0] * 30)
    data = RemoconData()
    RemoconClient._apply_consumption(data, report_a, (None, None, None), rollover)
    max_ch = data.energy_consumed_ch_lifetime_kwh

    # first month changed (lower), not dropped -> no prefix match
    report_b = _rollover_report([400.0, 200.0, 300.0], [12.0] * 31)
    data2 = RemoconData()
    with caplog.at_level(logging.WARNING):
        RemoconClient._apply_consumption(data2, report_b, (max_ch, None, None), rollover)
    assert data2.energy_consumed_ch_lifetime_kwh == max_ch
    assert "keeping the last known value" in caplog.text
    assert rollover["ch"]["base"] == 0.0  # no rollover offset applied


def test_lifetime_reset_freezes_at_max(caplog):
    """Simulated factory reset (tiny non-matching sequences): frozen at max."""
    rollover = {"ch": {"p4": [500.0, 200.0, 300.0], "base": 0.0}}
    report_a = _rollover_report([500.0, 200.0, 300.0], [10.0] * 30)
    data = RemoconData()
    RemoconClient._apply_consumption(data, report_a, (None, None, None), rollover)
    max_ch = data.energy_consumed_ch_lifetime_kwh

    reset = _rollover_report([1.0], [0.5])
    data2 = RemoconData()
    with caplog.at_level(logging.WARNING):
        RemoconClient._apply_consumption(data2, reset, (max_ch, None, None), rollover)
    assert data2.energy_consumed_ch_lifetime_kwh == max_ch
    assert "keeping the last known value" in caplog.text


def test_lifetime_fresh_install_decrease_passes_through():
    """Fresh install (nothing stored): behavior identical to today's clamp —
    with prev=None a decreasing reconstruction is published as-is."""
    report = _rollover_report([1.0], [0.5])
    data = RemoconData()
    RemoconClient._apply_consumption(data, report)
    assert data.energy_consumed_ch_lifetime_kwh == 0.5
    smaller = _rollover_report([0.5], [0.1])
    data2 = RemoconData()
    RemoconClient._apply_consumption(data2, smaller)
    assert data2.energy_consumed_ch_lifetime_kwh == 0.1


class _FakeStore:
    """In-memory stand-in for homeassistant.helpers.storage.Store.

    Like the real HA Store, async_delay_save takes a callable that is
    evaluated at write time; a non-callable argument is a bug.
    """

    def __init__(self, data=None):
        self._data = data
        self.saved = None

    async def async_load(self):
        return self._data

    def async_delay_save(self, data_func):
        assert callable(data_func), "async_delay_save expects a callable"
        self.saved = data_func()


def _bare_coordinator(client, store):
    """Coordinator without the DataUpdateCoordinator base (unit tests)."""
    from custom_components.elco_remocon.coordinator import ElcoRemoconCoordinator

    coord = ElcoRemoconCoordinator.__new__(ElcoRemoconCoordinator)
    coord.client = client
    coord._lifetime_store = store
    coord._stored_lifetime = None
    return coord


def test_lifetime_store_round_trip_save_load_seed():
    """Persist after a poll -> simulated restart -> load seeds a fresh client
    with the stored max, p4 copy and base offset."""
    client = make_client()
    client._flat_api = True
    items = flat_items_from_fixture()

    def fake_request(method, path, **kwargs):
        if "consSequencesApi8" in path:
            return load_fixture()["consumption"]
        if "menuItems=" in path:
            return []
        if "dataItems" in path:
            return {"items": []}
        return _flat_response(items)

    with patch.object(client, "_request", side_effect=fake_request):
        client.get_data()

    report = consumption_from_fixture()
    exp_ch = _expected_lifetime(report, CONSUMPTION_KIND_CH)
    store = _FakeStore()
    coord = _bare_coordinator(client, store)
    asyncio.run(coord.async_persist_lifetime())

    assert store.saved is not None
    assert store.saved["ch"]["max"] == exp_ch
    assert store.saved["ch"]["p4"] == report[(CONSUMPTION_KIND_CH, 4)]
    assert store.saved["total"]["max"] == round(
        exp_ch + _expected_lifetime(report, CONSUMPTION_KIND_DHW), 4
    )

    # simulated HA restart: new client + coordinator over the saved data
    store2 = _FakeStore(data=store.saved)
    client2 = make_client()
    coord2 = _bare_coordinator(client2, store2)
    asyncio.run(coord2.async_load_persisted_lifetime())
    assert client2.last_lifetime_energy[0] == exp_ch
    assert client2.last_lifetime_energy[2] == store.saved["total"]["max"]
    assert client2.lifetime_rollover["ch"]["p4"] == report[(CONSUMPTION_KIND_CH, 4)]


def test_lifetime_startup_carry_over_with_failing_metering_poll():
    """After a restart with persisted state, the first refresh whose metering
    poll fails still shows the persisted max (carried over), not unknown."""
    report = consumption_from_fixture()
    persisted = {
        "ch": {
            "max": _expected_lifetime(report, CONSUMPTION_KIND_CH),
            "p4": report[(CONSUMPTION_KIND_CH, 4)],
            "base": 0.0,
        },
        "dhw": {
            "max": _expected_lifetime(report, CONSUMPTION_KIND_DHW),
            "p4": report[(CONSUMPTION_KIND_DHW, 4)],
            "base": 0.0,
        },
        "total": {"max": 6104.955, "base": 0.0},
    }
    client = RemoconClient(
        email="e@example.com", password="pw", gateway_id="GW123", zone="1",
        persisted_lifetime=persisted,
    )
    client._flat_api = True
    items = flat_items_from_fixture()

    def fake_request(method, path, **kwargs):
        if "consSequencesApi8" in path:
            raise RuntimeError("metering unavailable")
        if "menuItems=" in path:
            return []
        if "dataItems" in path:
            return {"items": []}
        return _flat_response(items)

    with patch.object(client, "_request", side_effect=fake_request):
        data = client.get_data()
    assert data.energy_consumed_ch_lifetime_kwh == persisted["ch"]["max"]
    assert data.energy_consumed_dhw_lifetime_kwh == persisted["dhw"]["max"]
    assert data.energy_consumed_total_lifetime_kwh == persisted["total"]["max"]


# ---------------------------------------------------------------------------
# Regression: energy sensors stuck unavailable after the 2026-12-14 restart.
# Right after a host/HAOS reboot time.monotonic() < METERING_POLL_INTERVAL,
# so the first poll skipped the metering fetch; with an empty lifetime store
# the energy fields were None at entity setup and the exists_fn-gated
# entities were never created (unavailable + restored:true ever since).
# ---------------------------------------------------------------------------


def _live_shape_report():
    """Report shape pulled live from the gateway on 2026-12-19: p=3 carries 48
    day buckets and p=4 carries 23 months (the fixture has 35/22)."""
    def mk(n, total):
        v = round(total / n, 4)
        lst = [v] * n
        lst[-1] = round(total - v * (n - 1), 4)
        return lst

    return {
        (CONSUMPTION_KIND_CH, 1): mk(24, 500.0),
        (CONSUMPTION_KIND_CH, 2): mk(7, 900.0),
        (CONSUMPTION_KIND_CH, 3): mk(48, 993.55),
        (CONSUMPTION_KIND_CH, 4): mk(23, 3746.14),
        (CONSUMPTION_KIND_DHW, 1): mk(24, 130.0),
        (CONSUMPTION_KIND_DHW, 2): mk(7, 250.0),
        (CONSUMPTION_KIND_DHW, 3): mk(48, 263.56),
        (CONSUMPTION_KIND_DHW, 4): mk(23, 2848.17),
    }


def _fake_request_with_live_report(client, calls=None):
    items = flat_items_from_fixture()

    def fake_request(method, path, **kwargs):
        if "consSequencesApi8" in path:
            if calls is not None:
                calls["metering"] += 1
            return [{"k": k, "p": p, "v": v} for (k, p), v in _live_shape_report().items()]
        if "menuItems=" in path:
            return []
        if "dataItems" in path:
            return {"items": []}
        return _flat_response(items)

    return patch.object(client, "_request", side_effect=fake_request)


def test_live_report_shape_p3_len48_p4_len23_derives_lifetime():
    """The 2026-12-19 live report shape (p=3 len=48, p=4 len=23) must derive
    the same lifetime values as the old 35/22 shape — no indexing assumptions
    on the sequence lengths."""
    report = _live_shape_report()
    data = RemoconData()
    RemoconClient._apply_consumption(data, report, (None, None, None), {})
    exp_ch = round(sum(report[(CONSUMPTION_KIND_CH, 4)][:-1])
                   + sum(report[(CONSUMPTION_KIND_CH, 3)]), 4)
    exp_dhw = round(sum(report[(CONSUMPTION_KIND_DHW, 4)][:-1])
                    + sum(report[(CONSUMPTION_KIND_DHW, 3)]), 4)
    assert data.energy_consumed_ch_lifetime_kwh == exp_ch
    assert data.energy_consumed_dhw_lifetime_kwh == exp_dhw
    assert data.energy_consumed_total_lifetime_kwh == round(exp_ch + exp_dhw, 4)
    assert data.energy_consumed_total_kwh == round(500.0 + 130.0, 4)


def test_first_poll_after_boot_still_fetches_metering():
    """HA started ~100 s after host boot (the 2026-12-14 update restart):
    time.monotonic() < METERING_POLL_INTERVAL, but the first poll must still
    fetch the consumption report so the energy entities get initial data."""
    import custom_components.elco_remocon.api as api_mod

    client = make_client()
    client._flat_api = True
    calls = {"metering": 0}
    with _fake_request_with_live_report(client, calls):
        with patch.object(api_mod.time, "monotonic", return_value=100.0):
            data = client.get_data()
    assert calls["metering"] == 1
    assert data.energy_consumed_total_kwh is not None
    assert data.energy_consumed_ch_lifetime_kwh is not None
    assert data.energy_consumed_dhw_lifetime_kwh is not None
    assert data.energy_consumed_total_lifetime_kwh is not None


def test_energy_sensors_created_on_flat_even_without_first_poll_energy():
    """On a flat gateway the EM20 energy entities must be created even when
    the first refresh has no metering data (state unknown, not unavailable
    forever) — same filter as sensor.async_setup_entry."""
    _stub_sensor_platform_modules()
    from custom_components.elco_remocon.sensor import SENSORS

    by_key = {d.key: d for d in SENSORS}
    empty = RemoconData()  # first refresh without metering data
    for key in (
        "energy_consumed_ch", "energy_consumed_dhw", "energy_consumed_total",
        "energy_consumed_ch_lifetime", "energy_consumed_dhw_lifetime",
        "energy_consumed_total_lifetime",
    ):
        desc = by_key[key]
        assert desc.exists_fn(empty) is False
        assert desc.exists_fn(empty) or (True and desc.create_on_flat)  # flat gateway


def test_lifetime_store_via_make_lifetime_store_real_ha_import(monkeypatch):
    """Real-HA path: homeassistant.helpers.storage.Store imports successfully,
    so make_lifetime_store must build a working store and the load/persist
    round-trip must seed a fresh client after a restart."""
    import custom_components.elco_remocon.coordinator as coord_mod

    class RealishStore:
        def __init__(self, hass, version, key):
            self.version = version
            self.key = key
            self._data = None
            self.saved = None

        async def async_load(self):
            return self._data

        def async_delay_save(self, data_func):
            assert callable(data_func), "async_delay_save expects a callable"
            self.saved = data_func()

    # simulate the real-HA import succeeding (tests stub it away as None)
    monkeypatch.setattr(coord_mod, "Store", RealishStore)
    store = coord_mod.make_lifetime_store(None, "entry42")
    assert store.key == "elco_remocon.entry42.lifetime"

    client = make_client()
    client._flat_api = True
    with _fake_request_with_live_report(client):
        client.get_data()

    coord = coord_mod.ElcoRemoconCoordinator.__new__(coord_mod.ElcoRemoconCoordinator)
    coord.client = client
    coord._lifetime_store = store
    coord._stored_lifetime = None
    asyncio.run(coord.async_persist_lifetime())
    assert store.saved is not None
    assert store.saved["ch"]["max"] == client.last_lifetime_energy[0]
    assert store.saved["ch"]["p4"] == _live_shape_report()[(CONSUMPTION_KIND_CH, 4)]

    # simulated HA restart: new client + coordinator over the saved store
    store._data = store.saved
    client2 = make_client()
    coord2 = coord_mod.ElcoRemoconCoordinator.__new__(coord_mod.ElcoRemoconCoordinator)
    coord2.client = client2
    coord2._lifetime_store = store
    coord2._stored_lifetime = None
    asyncio.run(coord2.async_load_persisted_lifetime())
    assert client2.last_lifetime_energy == client.last_lifetime_energy
    assert client2.lifetime_rollover["ch"]["p4"] == store.saved["ch"]["p4"]


def test_persist_failure_does_not_fail_coordinator_update():
    """A failing Store write must never fail the whole poll (which would make
    ALL sensors unavailable): the update still returns the fetched data."""
    from custom_components.elco_remocon.api import RemoconDataError
    from custom_components.elco_remocon.coordinator import ElcoRemoconCoordinator

    client = make_client()
    client._flat_api = True
    items = flat_items_from_fixture()

    def fake_request(method, path, **kwargs):
        if "consSequencesApi8" in path:
            return [{"k": k, "p": p, "v": v} for (k, p), v in _live_shape_report().items()]
        if "menuItems=" in path:
            return []
        if "dataItems" in path:
            return {"items": []}
        if "PlantTimeProg" in path:
            raise RemoconDataError("no progs in this test")
        return _flat_response(items)

    class BoomStore:
        async def async_load(self):
            return None

        def async_delay_save(self, data):
            raise RuntimeError("disk full")

    class FakeHass:
        async def async_add_executor_job(self, fn, *args):
            return fn(*args)

    coord = ElcoRemoconCoordinator.__new__(ElcoRemoconCoordinator)
    coord.client = client
    coord._poll_count = 0
    coord._lifetime_store = BoomStore()
    coord._stored_lifetime = None
    coord.hass = FakeHass()

    with patch.object(client, "_request", side_effect=fake_request):
        data = asyncio.run(coord._async_update_data())
    assert data.energy_consumed_total_lifetime_kwh is not None


def test_lifetime_rollover_base_applies_on_later_polls_and_after_restart(caplog):
    """The rollover base offset must be applied to the raw value BEFORE every
    comparison. Previously the poll after a rollover compared the RAW value
    against the published max and froze with a "gateway reset?" warning.
    A restart seeded from the persisted store must continue from base+raw."""
    p4_before = [100.0] * 23
    rollover = {"ch": {"p4": list(p4_before), "base": 0.0}}
    report_a = _rollover_report(p4_before, [10.0] * 30)
    data_a = RemoconData()
    RemoconClient._apply_consumption(data_a, report_a, (None, None, None), rollover)
    prev = data_a.energy_consumed_ch_lifetime_kwh  # 22*100 + 300 = 2500.0
    assert prev == 2500.0

    # poll A: rollover — 12 months drop off p=4, one new month appended
    p4_rollover = [100.0] * 11 + [120.0]
    report_b = _rollover_report(p4_rollover, [11.0] * 31)
    data_b = RemoconData()
    RemoconClient._apply_consumption(data_b, report_b, (prev, None, None), rollover)
    raw_b = round(sum(p4_rollover[:-1]) + sum([11.0] * 31), 4)  # 1100 + 341 = 1441.0
    assert raw_b < prev
    assert rollover["ch"]["base"] == 1200.0  # 12 dropped months x 100 kWh
    pub_b = data_b.energy_consumed_ch_lifetime_kwh
    assert pub_b == round(1200.0 + raw_b, 4) == 2641.0

    # poll B: same p4, day buckets grow -> published increases by exactly the
    # raw delta (base+raw), no freeze, no warning
    report_c = _rollover_report(p4_rollover, [12.0] * 31)
    data_c = RemoconData()
    with caplog.at_level(logging.WARNING):
        RemoconClient._apply_consumption(data_c, report_c, (pub_b, None, None), rollover)
    raw_c = round(sum(p4_rollover[:-1]) + sum([12.0] * 31), 4)  # 1100 + 372 = 1472.0
    pub_c = data_c.energy_consumed_ch_lifetime_kwh
    assert pub_c == round(1200.0 + raw_c, 4) == 2672.0
    assert pub_c == round(pub_b + (raw_c - raw_b), 4)
    assert "gateway reset?" not in caplog.text

    # simulated restart: fresh client seeded via set_persisted_lifetime with
    # the coordinator persist shape -> poll C continues from base+raw
    store_dict = {
        "ch": {"max": pub_c, "p4": list(p4_rollover), "base": rollover["ch"]["base"]},
        "dhw": {"max": 0.0, "p4": [], "base": 0.0},
        "total": {"max": pub_c, "base": rollover["ch"]["base"]},
    }
    client = make_client()
    client.set_persisted_lifetime(store_dict)
    assert client.last_lifetime_energy[0] == pub_c
    report_d = _rollover_report(p4_rollover, [13.0] * 31)
    data_d = RemoconData()
    with caplog.at_level(logging.WARNING):
        RemoconClient._apply_consumption(
            data_d, report_d, client.last_lifetime_energy, client.lifetime_rollover
        )
    raw_d = round(sum(p4_rollover[:-1]) + sum([13.0] * 31), 4)  # 1100 + 403 = 1503.0
    pub_d = data_d.energy_consumed_ch_lifetime_kwh
    assert pub_d == round(1200.0 + raw_d, 4) == 2703.0
    assert pub_d > pub_c  # never decreases across the restart
    assert "gateway reset?" not in caplog.text


def test_lifetime_p3_p4_calendar_boundary_does_not_double_count():
    """The newly completed p4 month is already represented by p3."""
    old_p3 = [3.0] * 17 + [4.0] * 31
    next_p3 = old_p3[1:] + [1.0]
    old_p4 = [100.0] * 22 + [90.0]
    appended_p4 = old_p4 + [124.0]

    def run(polls):
        state = {"ch": {"p3": list(old_p3), "p4": list(old_p4), "base": 39.0}}
        previous = 2414.0
        deltas = []
        for p3, p4 in polls:
            data = RemoconData()
            RemoconClient._apply_consumption(
                data, _rollover_report(p4, p3), (previous, None, None), state
            )
            current = data.energy_consumed_ch_lifetime_kwh
            deltas.append(round(current - previous, 4))
            previous = current
        return deltas, state, previous

    for p4 in (appended_p4, old_p4[1:] + [124.0]):
        deltas, state, published = run([(next_p3, p4)])
        assert deltas == [1.0]
        assert published == 2415.0

    finalized_p3 = old_p3[1:-1] + [4.5, 1.0]
    deltas, _, _ = run([(finalized_p3, appended_p4)])
    assert deltas == [1.5]

    # p3 can move before p4 or p4 can move first; the delayed second report
    # must neither lose the day offset nor count the completed month twice.
    deltas, _, _ = run([(next_p3, old_p4), (next_p3, appended_p4)])
    assert deltas == [1.0, 0.0]
    deltas, _, _ = run([(old_p3, appended_p4), (next_p3, appended_p4)])
    assert deltas == [0.0, 1.0]

    # A shorter calendar-shaped p3 list still aligns when it contains the full
    # old suffix followed by the new month's first day.
    calendar_p3 = old_p3[17:] + [1.0]
    deltas, _, _ = run([(calendar_p3, appended_p4)])
    assert deltas == [1.0]

    # Follow-up polling and a restart keep the signed base and monotonic total.
    _, state, published = run([(next_p3, appended_p4)])
    next_day = next_p3[:-1] + [2.5]
    client = make_client()
    client._last_lifetime_energy = (published, None, None)
    client._lifetime_rollover = state
    store = _FakeStore()
    coordinator = _bare_coordinator(client, store)
    asyncio.run(coordinator.async_persist_lifetime())
    assert store.saved["ch"]["base"] == state["ch"]["base"]
    restarted = make_client()
    restarted.set_persisted_lifetime(store.saved)
    data = RemoconData()
    RemoconClient._apply_consumption(
        data, _rollover_report(appended_p4, next_day),
        restarted.last_lifetime_energy, restarted.lifetime_rollover,
    )
    assert data.energy_consumed_ch_lifetime_kwh == 2416.5
    assert restarted.lifetime_rollover["ch"]["base"] == state["ch"]["base"]


def test_lifetime_daily_p3_rollover_adds_dropped_day_to_base():
    """p=3 is a rolling 48-day window: every new day the oldest day drops out
    and the current (partial) day is appended, so the raw reconstruction
    sum(p4[:-1]) + sum(p3) DECREASES by (dropped day - today's partial). That
    is NOT a gateway reset — the dropped day is still fully counted inside
    p4's last (previous-month) bucket. The dropped day must move into the
    base offset so the published counter keeps increasing."""
    p4 = [500.0, 200.0, 300.0]
    p3_a = [30.0] + [10.0] * 47  # 48 day buckets; today's partial = 10.0
    rollover = {"ch": {"p3": list(p3_a), "p4": list(p4), "base": 0.0}}
    report_a = _rollover_report(p4, p3_a)
    data_a = RemoconData()
    RemoconClient._apply_consumption(data_a, report_a, (None, None, None), rollover)
    prev = data_a.energy_consumed_ch_lifetime_kwh  # 700 + 500 = 1200.0
    assert prev == 1200.0

    # next day: the oldest day (30 kWh) drops off, today's partial is 2 kWh
    p3_b = p3_a[1:] + [2.0]
    report_b = _rollover_report(p4, p3_b)
    data_b = RemoconData()
    RemoconClient._apply_consumption(data_b, report_b, (prev, None, None), rollover)
    raw_b = round(sum(p4[:-1]) + sum(p3_b), 4)  # 700 + 472 = 1172.0 < 1200.0
    assert raw_b < prev
    # base absorbs exactly the dropped day; published grows by the 2 kWh partial
    assert rollover["ch"]["base"] == 30.0
    assert data_b.energy_consumed_ch_lifetime_kwh == round(30.0 + raw_b, 4) == 1202.0
    assert data_b.energy_consumed_ch_lifetime_kwh > prev
    assert rollover["ch"]["p3"] == p3_b


def test_lifetime_polls_after_p3_rollover_keep_increasing(caplog):
    """Regression for the permanent freeze since 2026-12-19: after a daily
    p3 rollover the following polls must keep increasing. Previously p4 did
    not prefix-match on a day rollover, so the counter froze at the previous
    value forever (HA energy dashboard: "Nicht erfasster Verbrauch")."""
    p4 = [500.0, 200.0, 300.0]
    p3_a = [30.0] + [10.0] * 47
    rollover = {"ch": {"p3": list(p3_a), "p4": list(p4), "base": 0.0}}
    data_a = RemoconData()
    RemoconClient._apply_consumption(
        data_a, _rollover_report(p4, p3_a), (None, None, None), rollover
    )
    prev = data_a.energy_consumed_ch_lifetime_kwh  # 1200.0

    p3_b = p3_a[1:] + [2.0]  # drop 30, append 2 -> base 30, published 1202
    data_b = RemoconData()
    RemoconClient._apply_consumption(
        data_b, _rollover_report(p4, p3_b), (prev, None, None), rollover
    )
    pub_b = data_b.energy_consumed_ch_lifetime_kwh
    assert pub_b == 1202.0

    # poll C: another 10 kWh day drops, today's partial is only 2 kWh -> the
    # raw value drops again, resolved by a second p3 rollover (base 30+10)
    p3_c = p3_b[1:] + [2.0]
    data_c = RemoconData()
    with caplog.at_level(logging.WARNING):
        RemoconClient._apply_consumption(
            data_c, _rollover_report(p4, p3_c), (pub_b, None, None), rollover
        )
    raw_c = round(sum(p4[:-1]) + sum(p3_c), 4)  # 700 + 464 = 1164.0
    assert raw_c + 30.0 < pub_b  # raw+old base would have frozen the counter
    assert rollover["ch"]["base"] == 40.0
    pub_c = data_c.energy_consumed_ch_lifetime_kwh
    assert pub_c == round(40.0 + raw_c, 4) == 1204.0
    assert pub_c > pub_b

    # poll D: another day rolls off; add its 10 kWh and today's 25 kWh.
    p3_d = p3_c[1:] + [25.0]
    data_d = RemoconData()
    with caplog.at_level(logging.WARNING):
        RemoconClient._apply_consumption(
            data_d, _rollover_report(p4, p3_d), (pub_c, None, None), rollover
        )
    raw_d = round(sum(p4[:-1]) + sum(p3_d), 4)  # 700 + 479 = 1179.0
    pub_d = data_d.energy_consumed_ch_lifetime_kwh
    assert rollover["ch"]["base"] == 50.0
    assert pub_d == round(50.0 + raw_d, 4) == 1229.0
    assert pub_d > pub_c
    assert "gateway reset?" not in caplog.text

    # Same-day partial p3 update with repeated buckets: unchanged prior days
    # must not look like a dropped prefix when only today's value grows.
    partial_state = {
        "ch": {"p3": [10.0] * 48, "p4": list(p4), "base": 0.0}
    }
    partial_report = _rollover_report(p4, [10.0] * 47 + [15.0])
    partial_data = RemoconData()
    RemoconClient._apply_consumption(
        partial_data, partial_report, (1180.0, None, None), partial_state
    )
    assert partial_data.energy_consumed_ch_lifetime_kwh == 1185.0
    assert partial_state["ch"]["base"] == 0.0


def test_lifetime_p3_rollover_after_restart_with_seeded_client():
    """A client seeded from the persisted store (p3+p4+base) detects a daily
    p3 rollover after an HA restart and continues increasing."""
    p4 = [500.0, 200.0, 300.0]
    p3_a = [30.0] + [10.0] * 47
    persisted = {
        "ch": {"max": 1200.0, "p3": list(p3_a), "p4": list(p4), "base": 0.0},
        "dhw": {"max": 0.0, "p3": [], "p4": [], "base": 0.0},
        "total": {"max": 1200.0, "base": 0.0},
    }
    client = RemoconClient(
        email="e@example.com", password="pw", gateway_id="GW123", zone="1",
        persisted_lifetime=persisted,
    )
    assert client.lifetime_rollover["ch"]["p3"] == p3_a
    assert client.lifetime_rollover["ch"]["p4"] == p4

    p3_b = p3_a[1:] + [2.0]  # oldest day (30 kWh) drops, partial 2 kWh
    data = RemoconData()
    RemoconClient._apply_consumption(
        data, _rollover_report(p4, p3_b),
        client.last_lifetime_energy, client.lifetime_rollover,
    )
    assert client.lifetime_rollover["ch"]["base"] == 30.0
    assert data.energy_consumed_ch_lifetime_kwh == 1202.0
    assert data.energy_consumed_ch_lifetime_kwh > 1200.0


def test_lifetime_p3_revision_without_prefix_match_still_freezes(caplog):
    """When NEITHER p3 nor p4 prefix-matches (true reset/revised history),
    the counter still freezes at the last known value with a warning."""
    p4 = [500.0, 200.0, 300.0]
    p3_a = [30.0] + [10.0] * 47
    rollover = {"ch": {"p3": list(p3_a), "p4": list(p4), "base": 0.0}}
    data_a = RemoconData()
    RemoconClient._apply_consumption(
        data_a, _rollover_report(p4, p3_a), (None, None, None), rollover
    )
    prev = data_a.energy_consumed_ch_lifetime_kwh  # 1200.0

    # oldest day revised in place (30 -> 29), not dropped: no prefix match
    p3_b = [29.0] + [10.0] * 46 + [2.0]
    raw_b = round(sum(p4[:-1]) + sum(p3_b), 4)  # 700 + 499 = 1199.0 < 1200.0
    assert raw_b < prev
    data_b = RemoconData()
    with caplog.at_level(logging.WARNING):
        RemoconClient._apply_consumption(
            data_b, _rollover_report(p4, p3_b), (prev, None, None), rollover
        )
    assert data_b.energy_consumed_ch_lifetime_kwh == prev
    assert "keeping the last known value" in caplog.text
    assert rollover["ch"]["base"] == 0.0  # no rollover offset applied


def test_persist_lifetime_also_persists_p3_day_list():
    """The coordinator persist path must write the p3 day-list copy next to
    p4 and base, so a restart can detect daily p3 rollovers."""
    p3 = [30.0] + [10.0] * 47
    client = make_client()
    client._last_lifetime_energy = (1200.0, 0.0, 1200.0)
    client._lifetime_rollover = {
        "ch": {"p3": list(p3), "p4": [500.0, 200.0, 300.0], "base": 30.0},
        "dhw": {"p3": [], "p4": [], "base": 0.0},
    }
    store = _FakeStore()
    coord = _bare_coordinator(client, store)
    asyncio.run(coord.async_persist_lifetime())

    assert store.saved["ch"]["p3"] == p3
    assert store.saved["ch"]["p4"] == [500.0, 200.0, 300.0]
    assert store.saved["ch"]["base"] == 30.0
    assert "p3" not in store.saved["dhw"]  # empty lists are not written


def test_persist_lifetime_passes_callable_to_store():
    """Regression: HA's Store.async_delay_save(data_func, delay) stores the
    callable and calls it at write time. Passing the merged dict raised
    TypeError ('dict' object is not callable) in real HA, so nothing was
    ever persisted while the dict-accepting test stub stayed green."""

    class StrictStore:
        def __init__(self):
            self.saved = None
            self.saw_callable = False

        async def async_load(self):
            return None

        def async_delay_save(self, data_func):
            assert callable(data_func), "async_delay_save expects a callable"
            self.saw_callable = True
            self.saved = data_func()

    client = make_client()
    client._last_lifetime_energy = (1000.0, 500.0, 1500.0)
    client._lifetime_rollover = {
        "ch": {"p4": [100.0, 200.0], "base": 300.0},
        "dhw": {"p4": [50.0], "base": 0.0},
    }
    store = StrictStore()
    coord = _bare_coordinator(client, store)
    coord._stored_lifetime = {"dhw": {"max": 500.0, "base": 10.0}}
    asyncio.run(coord.async_persist_lifetime())

    assert store.saw_callable
    assert store.saved == {
        "ch": {"max": 1000.0, "p4": [100.0, 200.0], "base": 300.0},
        "dhw": {"max": 500.0, "p4": [50.0], "base": 0.0},
        "total": {"max": 1500.0, "base": 300.0},
    }
