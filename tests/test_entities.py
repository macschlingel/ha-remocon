"""Exercise platform setup and entity values with small Home Assistant stubs."""

import asyncio
import importlib
import sys
import types
from dataclasses import dataclass
from enum import IntFlag, StrEnum
from unittest.mock import patch

import pytest

from custom_components.elco_remocon.api import RemoconClient, RemoconData
from custom_components.elco_remocon.const import DOMAIN, MODE_AUTOMATIC


NEW_SENSOR_KEYS = {"dhw_comfort_temp", "dhw_reduced_temp"}
NEW_BINARY_KEYS = {"flame_sensor", "heat_or_cool_request"}
EXISTING_SENSOR_KEYS = {
    "outside_temp", "desired_temp", "reduced_temp", "flow_temp",
    "system_pressure", "dhw_temp",
}
EXISTING_BINARY_KEYS = {
    "heating_active", "cooling_active", "heat_pump_on", "dhw_enabled",
}


@pytest.fixture(scope="module")
def platforms():
    """Provide only the HA imports required by the three platform modules."""

    class Entity:
        @property
        def unique_id(self):
            return self._attr_unique_id

    class CoordinatorEntity(Entity):
        def __class_getitem__(cls, item):
            return cls

        def __init__(self, coordinator):
            self.coordinator = coordinator

    @dataclass(kw_only=True)
    class EntityDescription:
        key: str
        translation_key: str

    class ClimateEntityFeature(IntFlag):
        TARGET_TEMPERATURE = 1
        PRESET_MODE = 2

    class HVACMode(StrEnum):
        OFF = "off"
        AUTO = "auto"
        HEAT = "heat"

    class HVACAction(StrEnum):
        OFF = "off"
        HEATING = "heating"
        COOLING = "cooling"
        IDLE = "idle"

    class WaterHeaterEntityFeature(IntFlag):
        TARGET_TEMPERATURE = 1
        OPERATION_MODE = 2

    with pytest.MonkeyPatch.context() as monkeypatch:
        def module(name, **attributes):
            value = types.ModuleType(name)
            value.__dict__.update(attributes)
            monkeypatch.setitem(sys.modules, name, value)
            return value

        module("homeassistant.components", __path__=[])
        module(
            "homeassistant.components.sensor",
            SensorDeviceClass=types.SimpleNamespace(
                TEMPERATURE="temperature", PRESSURE="pressure", POWER="power",
                ENERGY="energy", FREQUENCY="frequency", ENUM="enum",
            ),
            SensorStateClass=types.SimpleNamespace(
                MEASUREMENT="measurement", TOTAL_INCREASING="total_increasing",
            ),
            SensorEntity=type("SensorEntity", (Entity,), {}),
            SensorEntityDescription=EntityDescription,
        )
        module(
            "homeassistant.components.binary_sensor",
            BinarySensorDeviceClass=types.SimpleNamespace(HEAT="heat", COLD="cold", RUNNING="running"),
            BinarySensorEntity=type("BinarySensorEntity", (Entity,), {}),
            BinarySensorEntityDescription=EntityDescription,
        )
        module(
            "homeassistant.components.climate",
            ClimateEntity=type("ClimateEntity", (Entity,), {}),
            ClimateEntityFeature=ClimateEntityFeature,
            HVACMode=HVACMode,
            HVACAction=HVACAction,
        )
        module(
            "homeassistant.components.select",
            SelectEntity=type("SelectEntity", (Entity,), {}),
            SelectEntityDescription=EntityDescription,
        )
        module(
            "homeassistant.components.number",
            NumberEntity=type("NumberEntity", (Entity,), {}),
            NumberEntityDescription=EntityDescription,
        )
        module(
            "homeassistant.components.switch",
            SwitchEntity=type("SwitchEntity", (Entity,), {}),
            SwitchEntityDescription=EntityDescription,
        )
        module(
            "homeassistant.components.water_heater",
            WaterHeaterEntity=type("WaterHeaterEntity", (Entity,), {}),
            WaterHeaterEntityFeature=WaterHeaterEntityFeature,
        )
        module(
            "homeassistant.components.time",
            TimeEntity=type("TimeEntity", (Entity,), {}),
        )
        module("homeassistant.helpers.entity_platform", AddConfigEntryEntitiesCallback=object)
        module("homeassistant.helpers.typing", StateType=object)
        const = sys.modules["homeassistant.const"]
        monkeypatch.setattr(const, "EntityCategory", types.SimpleNamespace(DIAGNOSTIC="diagnostic", CONFIG="config"), raising=False)
        monkeypatch.setattr(const, "UnitOfPressure", types.SimpleNamespace(BAR="bar"), raising=False)
        monkeypatch.setattr(const, "UnitOfTemperature", types.SimpleNamespace(CELSIUS="°C"), raising=False)
        monkeypatch.setattr(const, "UnitOfPower", types.SimpleNamespace(WATT="W"), raising=False)
        monkeypatch.setattr(const, "UnitOfEnergy", types.SimpleNamespace(KILO_WATT_HOUR="kWh"), raising=False)
        monkeypatch.setattr(const, "UnitOfFrequency", types.SimpleNamespace(HERTZ="Hz"), raising=False)
        monkeypatch.setattr(const, "UnitOfElectricCurrent", types.SimpleNamespace(AMPERE="A"), raising=False)
        monkeypatch.setattr(const, "ATTR_TEMPERATURE", "temperature", raising=False)
        monkeypatch.setattr(
            sys.modules["homeassistant.helpers.update_coordinator"],
            "CoordinatorEntity", CoordinatorEntity, raising=False,
        )
        names = ("sensor", "binary_sensor", "climate", "select", "number", "switch", "water_heater", "time")
        module_names = [f"custom_components.elco_remocon.{name}" for name in names]
        for name in module_names:
            monkeypatch.delitem(sys.modules, name, raising=False)
        loaded = {
            name: importlib.import_module(module_name)
            for name, module_name in zip(names, module_names)
        }
        try:
            yield types.SimpleNamespace(**loaded)
        finally:
            for name in module_names:
                sys.modules.pop(name, None)


def setup_entities(platforms, data, zone="1", flat_api=False):
    coordinator = types.SimpleNamespace(
        data=data, client=types.SimpleNamespace(is_flat_api=flat_api),
    )
    entry_data = {"gateway_id": "GW123"}
    if zone is not None:
        entry_data["zone"] = zone
    entry = types.SimpleNamespace(entry_id="entry", data=entry_data)
    hass = types.SimpleNamespace(data={DOMAIN: {entry.entry_id: coordinator}})
    sensors = []
    binaries = []
    selects = []
    numbers = []
    switches = []
    water_heaters = []
    times = []
    asyncio.run(platforms.sensor.async_setup_entry(hass, entry, sensors.extend))
    asyncio.run(platforms.binary_sensor.async_setup_entry(hass, entry, binaries.extend))
    asyncio.run(platforms.select.async_setup_entry(hass, entry, selects.extend))
    asyncio.run(platforms.number.async_setup_entry(hass, entry, numbers.extend))
    asyncio.run(platforms.switch.async_setup_entry(hass, entry, switches.extend))
    asyncio.run(platforms.water_heater.async_setup_entry(hass, entry, water_heaters.extend))
    asyncio.run(platforms.time.async_setup_entry(hass, entry, times.extend))
    return types.SimpleNamespace(
        coordinator=coordinator, entry=entry, hass=hass,
        sensors={e.entity_description.key: e for e in sensors if hasattr(e, "entity_description")},
        schedule_sensors=[e for e in sensors if type(e).__name__ == "ElcoScheduleSensor"],
        schedule_day_sensors=[e for e in sensors if type(e).__name__ == "ElcoScheduleDaySensor"],
        binaries={entity.entity_description.key: entity for entity in binaries},
        selects={entity.entity_description.key: entity for entity in selects},
        numbers={entity.entity_description.key: entity for entity in numbers},
        switches={entity.entity_description.key: entity for entity in switches},
        water_heaters=water_heaters,
        times=times,
    )


def test_existing_sensor_and_binary_entities_are_preserved(platforms):
    state = setup_entities(platforms, RemoconData(
        outside_temp=-4.5, desired_temp=21.5, reduced_temp=18.0,
        flow_temperature=32.5, system_pressure=1.8, dhw_temp=48.0,
        dhw_enabled=True, dhw_available=True, heating_active=True,
        cooling_active=False, heat_pump_on=True,
    ))

    assert set(state.sensors) == EXISTING_SENSOR_KEYS
    assert set(state.binaries) == EXISTING_BINARY_KEYS
    assert {key: entity.native_value for key, entity in state.sensors.items()} == {
        "outside_temp": -4.5, "desired_temp": 21.5, "reduced_temp": 18.0,
        "flow_temp": 32.5, "system_pressure": 1.8, "dhw_temp": 48.0,
    }
    assert {key: entity.is_on for key, entity in state.binaries.items()} == {
        "heating_active": True, "cooling_active": False,
        "heat_pump_on": True, "dhw_enabled": True,
    }


def test_unknown_optional_fields_do_not_create_new_entities(platforms):
    state = setup_entities(platforms, RemoconData())

    assert not (set(state.sensors) & NEW_SENSOR_KEYS)
    assert not (set(state.binaries) & NEW_BINARY_KEYS)
    assert set(state.binaries) == EXISTING_BINARY_KEYS


@pytest.mark.parametrize("field, value", [
    ("flame_sensor", True),
    ("flame_sensor", False),
    ("heat_or_cool_request", True),
    ("heat_or_cool_request", False),
    ("dhw_comfort_temp", 0.0),
    ("dhw_reduced_temp", 0.0),
])
def test_each_optional_entity_is_created_independently_for_reported_values(platforms, field, value):
    state = setup_entities(platforms, RemoconData(**{field: value}))

    created_new = (set(state.sensors) & NEW_SENSOR_KEYS) | (set(state.binaries) & NEW_BINARY_KEYS)
    assert created_new == {field}
    assert state.coordinator.data.dhw_enabled is False
    if field in NEW_SENSOR_KEYS:
        assert state.sensors[field].native_value == value
    else:
        assert state.binaries[field].is_on is value


@pytest.mark.parametrize("zone, prefix", [
    (None, "GW123_"),
    ("1", "GW123_"),
    ("2", "GW123_zone_2_"),
])
def test_new_entities_use_stable_zone_ids_and_exact_translation_keys(platforms, zone, prefix):
    state = setup_entities(platforms, RemoconData(
        flame_sensor=False, heat_or_cool_request=True,
        dhw_comfort_temp=50.5, dhw_reduced_temp=40.5,
    ), zone=zone)

    for key in NEW_SENSOR_KEYS | NEW_BINARY_KEYS:
        entity = state.sensors.get(key) or state.binaries[key]
        assert entity.unique_id == f"{prefix}{key}"
        assert entity.entity_description.translation_key == key
    for key in NEW_SENSOR_KEYS:
        description = state.sensors[key].entity_description
        assert description.device_class == "temperature"
        assert description.native_unit_of_measurement == "°C"
        assert description.state_class is None


def test_optional_entities_return_unknown_when_values_disappear(platforms):
    state = setup_entities(platforms, RemoconData(
        flame_sensor=True, heat_or_cool_request=False,
        dhw_comfort_temp=50.5, dhw_reduced_temp=40.5,
    ))
    assert state.binaries["flame_sensor"].is_on is True
    assert state.binaries["heat_or_cool_request"].is_on is False
    assert state.sensors["dhw_comfort_temp"].native_value == 50.5
    assert state.sensors["dhw_reduced_temp"].native_value == 40.5

    state.coordinator.data = RemoconData()

    assert all(state.binaries[key].is_on is None for key in NEW_BINARY_KEYS)
    assert all(state.sensors[key].native_value is None for key in NEW_SENSOR_KEYS)


@pytest.mark.parametrize("flat_api", [False, True], ids=["legacy", "flat"])
@pytest.mark.parametrize("reported_state", [True, False, None], ids=["on", "off", "missing"])
def test_api_values_create_supported_entities_while_dhw_is_off(platforms, flat_api, reported_state):
    client = RemoconClient("e@example.com", "pw", "GW123")
    client._flat_api = flat_api
    response = (
        {"ok": True, "data": {"items": [
            {"id": "DhwMode", "value": "0"},
            *([] if reported_state is None else [
                {"id": "ZoneHeatRequest", "value": reported_state},
            ]),
            {"id": "DhwTimeProgComfortTemp", "value": "50.5"},
            {"id": "DhwTimeProgEconomyTemp", "value": "0"},
        ]}}
        if flat_api else {"ok": True, "data": {
            "plantData": {
                **({} if reported_state is None else {"flameSensor": reported_state}),
                "dhwEnabled": False,
                "dhwComfortTemp": {"value": "50.5"},
                "dhwReducedTemp": {"value": "0"},
            },
            "zoneData": (
                {} if reported_state is None else {"heatOrCoolRequest": reported_state}
            ),
        }}
    )
    with patch.object(client, "_request", return_value=response), patch.object(
        client, "_get_system_items", return_value={}
    ):
        data = client.get_data()
    state = setup_entities(platforms, data, flat_api=flat_api)

    assert data.dhw_enabled is False
    if reported_state is None:
        assert "heat_or_cool_request" not in state.binaries
    else:
        assert state.binaries["heat_or_cool_request"].is_on is reported_state
    assert state.sensors["dhw_comfort_temp"].native_value == 50.5
    assert state.sensors["dhw_reduced_temp"].native_value == 0.0
    if flat_api or reported_state is None:
        assert "flame_sensor" not in state.binaries
    else:
        assert state.binaries["flame_sensor"].is_on is reported_state


@pytest.mark.parametrize("heating, cooling, expected_action", [
    (False, False, "idle"),
    (True, False, "heating"),
    (False, True, "cooling"),
])
def test_climate_keeps_working_with_unknown_heat_or_cool_request(platforms, heating, cooling, expected_action):
    state = setup_entities(platforms, RemoconData(
        zone_mode=MODE_AUTOMATIC, room_temp=20.5, comfort_temp=21.5,
        heat_or_cool_request=None, heating_active=heating, cooling_active=cooling,
    ))
    entities = []
    asyncio.run(platforms.climate.async_setup_entry(state.hass, state.entry, entities.extend))

    assert len(entities) == 1
    climate = entities[0]
    assert climate.current_temperature == 20.5
    assert climate.target_temperature == 21.5
    assert climate.hvac_mode == "auto"
    assert climate.hvac_action == expected_action


DHW_CONTROL_KEYS = {
    "selects": {"dhw_mode"},
    "numbers": {"dhw_comfort_temperature", "dhw_reduced_temperature"},
    "switches": {"dhw_boost"},
}


def test_dhw_controls_are_created_while_dhw_mode_is_off(platforms):
    """DHW controls must exist whenever the gateway supports DHW, even if the
    current DHW mode is "disabled" — otherwise DHW can never be re-enabled."""
    state = setup_entities(platforms, RemoconData(
        dhw_available=True, dhw_enabled=False, dhw_mode=0,
        dhw_boost_available=True, dhw_boost=False,
        dhw_comfort_temp=50.5, dhw_reduced_temp=40.5, dhw_temp=48.0,
    ), flat_api=True)

    for attr, keys in DHW_CONTROL_KEYS.items():
        assert keys <= set(getattr(state, attr)), attr
    assert "quiet_mode" in state.switches
    assert len(state.water_heaters) == 1
    assert state.sensors["dhw_temp"].native_value == 48.0
    assert state.binaries["dhw_enabled"].is_on is False


def test_dhw_controls_are_skipped_when_gateway_has_no_dhw(platforms):
    state = setup_entities(platforms, RemoconData(dhw_available=False), flat_api=True)

    for attr, keys in DHW_CONTROL_KEYS.items():
        assert not (keys & set(getattr(state, attr))), attr
    assert state.water_heaters == []
    assert "dhw_temp" not in state.sensors
    # Unrelated controls are unaffected by the DHW capability flag.
    assert "zone_mode" in state.selects
    assert "zone_comfort_temperature" in state.numbers
    assert "quiet_mode" in state.switches


@pytest.mark.parametrize("flat_api", [False, True], ids=["legacy", "flat"])
def test_api_dhw_mode_off_keeps_controls_available(platforms, flat_api):
    client = RemoconClient("e@example.com", "pw", "GW123")
    client._flat_api = flat_api
    response = (
        {"ok": True, "data": {"items": [
            {"id": "ZoneComfortTemp", "value": 21},
            {"id": "DhwMode", "value": "0"},
            {"id": "IsDhwBoost", "value": "0"},
            {"id": "DhwStorageTemperature", "value": "48"},
            {"id": "DhwTimeProgComfortTemp", "value": "50.5"},
            {"id": "DhwTimeProgEconomyTemp", "value": "40.5"},
        ]}}
        if flat_api else {"ok": True, "data": {
            "plantData": {
                "dhwEnabled": False,
                "dhwMode": {"value": 0},
                "dhwStorageTemp": 48,
                "dhwComfortTemp": {"value": "50.5"},
                "dhwReducedTemp": {"value": "40.5"},
            },
            "zoneData": {},
        }}
    )
    with patch.object(client, "_request", return_value=response), patch.object(
        client, "_get_system_items", return_value={}
    ):
        data = client.get_data()

    assert data.dhw_available is True
    assert data.dhw_enabled is False
    state = setup_entities(platforms, data, flat_api=flat_api)
    # The DHW temperature sensor is created for both API families...
    assert "dhw_temp" in state.sensors
    if flat_api:
        # ...while the writable controls only exist for flat R2 gateways.
        for attr, keys in DHW_CONTROL_KEYS.items():
            assert keys <= set(getattr(state, attr)), attr
        assert len(state.water_heaters) == 1


def test_dhw_mode_select_switches_from_off_to_timed_after_reload(platforms):
    """Post-reload with DHW off, choosing "timed" must send DhwMode=1 to the gateway."""
    state = setup_entities(platforms, RemoconData(
        dhw_available=True, dhw_enabled=False, dhw_mode=0,
    ), flat_api=True)
    select = state.selects["dhw_mode"]
    assert select.current_option == "disabled"

    written_modes = []
    state.coordinator.client = types.SimpleNamespace(
        is_flat_api=True, set_dhw_mode=written_modes.append,
    )

    async def add_executor_job(fn, *args):
        return fn(*args)

    state.hass.async_add_executor_job = add_executor_job
    state.coordinator.async_request_refresh = lambda: asyncio.sleep(0)
    select.hass = state.hass

    asyncio.run(select.async_select_option("timed"))

    assert written_modes == [1]

# ----------------------------------------------------------------------
# Schedule read-back sensors and writable time entities
# ----------------------------------------------------------------------

SCHEDULE_PROG = {
    "timeProg": {
        "progId": 7,
        "weeklyPlan": {
            "allowedTemp": [0, 1],
            "maxSwitches": 6,
            "plans": [
                {"days": [
                    {"day": d, "slices": [
                        {"from": 0, "temp": 0},
                        {"from": 360, "temp": 1},
                        {"from": 1020, "temp": 0},
                    ]}
                    for d in range(7)
                ]},
            ],
        },
    }
}


def _schedule_data(**kwargs):
    return RemoconData(time_progs={7: SCHEDULE_PROG, 1: SCHEDULE_PROG}, **kwargs)


def test_schedule_day_sensors_created_7_per_writable_program(platforms):
    state = setup_entities(platforms, _schedule_data(), flat_api=True)
    # fixture data has progIds 1 and 7 -> 2 writable programs x 7 days = 14
    assert len(state.schedule_day_sensors) == 2 * 7
    assert not any("buffer" in e._attr_unique_id for e in state.schedule_day_sensors)
    dhw_mon = next(e for e in state.schedule_day_sensors if "schedule_dhw_d1" in e._attr_unique_id)
    assert dhw_mon._day == 1
    assert dhw_mon.native_value == "06:00-17:00"
    assert dhw_mon.extra_state_attributes["day"] == "mon"
    assert len(dhw_mon.extra_state_attributes["timeline"]) == 96
    z1_sat = next(e for e in state.schedule_day_sensors if "schedule_heating_z1_d6" in e._attr_unique_id)
    assert z1_sat.native_value == "06:00-17:00"


def test_schedule_sensors_created_only_with_programs(platforms):
    state = setup_entities(platforms, _schedule_data(), flat_api=True)
    keys = {e._attr_unique_id.rsplit("_", 1)[-1] for e in state.schedule_sensors}
    assert any("schedule_dhw" in e._attr_unique_id for e in state.schedule_sensors)
    assert any("schedule_heating_z1" in e._attr_unique_id for e in state.schedule_sensors)
    # buffer progIds 4-6 are absent -> no buffer sensor
    assert not any("schedule_buffer" in e._attr_unique_id for e in state.schedule_sensors)
    # non-flat gateway -> no schedule sensors at all
    state2 = setup_entities(platforms, _schedule_data(), flat_api=False)
    assert state2.schedule_sensors == []


def test_schedule_sensor_state_and_attributes(platforms):
    state = setup_entities(platforms, _schedule_data(), flat_api=True)
    sensor = next(e for e in state.schedule_sensors if "schedule_dhw" in e._attr_unique_id)
    # every day has the 06:00-17:00 comfort block
    assert sensor.native_value == "06:00-17:00"
    attrs = sensor.extra_state_attributes
    assert set(attrs["weekly"].keys()) == {"sun", "mon", "tue", "wed", "thu", "fri", "sat"}
    assert attrs["weekly"]["mon"][1] == {"from": "06:00", "temp": 1}
    assert len(attrs["timeline"]) == 96
    assert attrs["timeline"][24] == "comfort"   # 06:00
    assert attrs["timeline"][23] == "reduced"   # 05:45
    assert attrs["timeline"][68] == "reduced"   # 17:00


def test_time_entities_created_per_program_per_day(platforms):
    state = setup_entities(platforms, _schedule_data(), flat_api=True)
    # one start/end pair per writable program (z1 + dhw) PER DAY (7 days);
    # buffer progIds 4-6 are read-only (SetTimeProg rejects them).
    assert len(state.times) == 2 * 2 * 7
    assert not any("buffer" in t._attr_unique_id for t in state.times)
    starts = [t for t in state.times if t._part == "start" and "dhw" in t._attr_unique_id]
    assert len(starts) == 7
    days = {t._day for t in starts}
    assert days == {0, 1, 2, 3, 4, 5, 6}
    mon_start = next(t for t in starts if t._day == 1)
    assert mon_start.native_value.hour == 6 and mon_start.native_value.minute == 0
    ends = [t for t in state.times if t._part == "end" and "dhw" in t._attr_unique_id]
    assert next(t for t in ends if t._day == 1).native_value.hour == 17


def test_time_entities_absent_without_flat_api(platforms):
    state = setup_entities(platforms, _schedule_data(), flat_api=False)
    assert state.times == []


def test_time_entity_write_calls_set_time_prog_day_blocks_for_its_day(platforms):
    from datetime import time as dt_time
    state = setup_entities(platforms, _schedule_data(), flat_api=True)
    written = []
    state.coordinator.client = types.SimpleNamespace(
        is_flat_api=True,
        set_time_prog_day_blocks=lambda prog, day, blocks: written.append((prog, day, blocks)),
    )

    async def add_executor_job(fn, *args):
        return fn(*args)

    state.hass.async_add_executor_job = add_executor_job
    state.coordinator.async_request_refresh = lambda: asyncio.sleep(0)

    # Wednesday (day 3) end entity: write 18:30 -> only day 3 changes
    end_entity = next(
        t for t in state.times
        if "schedule_dhw_d3_end" in t._attr_unique_id
    )
    end_entity.hass = state.hass
    asyncio.run(end_entity.async_set_value(dt_time(18, 30)))
    assert written == [(7, 3, [("06:00", "18:30")])]

    # Sunday (day 0) start entity: write 05:15 -> only day 0 changes
    written.clear()
    start_entity = next(
        t for t in state.times
        if "schedule_dhw_d0_start" in t._attr_unique_id
    )
    start_entity.hass = state.hass
    asyncio.run(start_entity.async_set_value(dt_time(5, 15)))
    assert written == [(7, 0, [("05:15", "17:00")])]


def test_time_entity_write_keeps_other_blocks_of_the_day(platforms):
    """Finding 1b: editing block 1's start must send ALL of the day's blocks
    (old code sent only block 1, silently deleting the other blocks)."""
    from datetime import time as dt_time
    two_block_day = [
        {"from": 0, "temp": 0},
        {"from": 360, "temp": 1},
        {"from": 480, "temp": 0},
        {"from": 1020, "temp": 1},
        {"from": 1320, "temp": 0},
    ]
    one_block = [
        {"from": 0, "temp": 0},
        {"from": 360, "temp": 1},
        {"from": 1020, "temp": 0},
    ]
    prog = {
        "timeProg": {
            "progId": 7,
            "weeklyPlan": {
                "allowedTemp": [0, 1],
                "maxSwitches": 6,
                "plans": [{"days": [
                    {"day": d, "slices": two_block_day if d == 1 else one_block}
                    for d in range(7)
                ]}],
            },
        },
    }
    state = setup_entities(
        platforms, RemoconData(time_progs={7: prog, 1: prog}), flat_api=True
    )
    written = []
    state.coordinator.client = types.SimpleNamespace(
        is_flat_api=True,
        set_time_prog_day_blocks=lambda p, d, blocks: written.append((p, d, blocks)),
    )

    async def add_executor_job(fn, *args):
        return fn(*args)

    state.hass.async_add_executor_job = add_executor_job
    state.coordinator.async_request_refresh = lambda: asyncio.sleep(0)

    # Monday (day 1) start entity: write 07:00 -> block 1 becomes 07:00-08:00,
    # the evening block 17:00-22:00 must still be sent.
    start_entity = next(
        t for t in state.times
        if "schedule_dhw_d1_start" in t._attr_unique_id
    )
    start_entity.hass = state.hass
    asyncio.run(start_entity.async_set_value(dt_time(7, 0)))
    assert written == [(7, 1, [("07:00", "08:00"), ("17:00", "22:00")])]


def test_bsb_gateway_gets_water_heater_with_on_eco_off(platforms):
    """Legacy BSB gateways (Remocon-Net B) expose DHW writes via bsbPlantData,
    so the water heater must be created with the Siemens Off/On/Eco modes."""
    state = setup_entities(platforms, RemoconData(
        dhw_available=True, dhw_enabled=True, dhw_mode=1,
        dhw_comfort_temp=55.0, dhw_reduced_temp=40.0, dhw_temp=54.0,
    ), flat_api=False)

    assert len(state.water_heaters) == 1
    heater = state.water_heaters[0]
    assert heater._attr_operation_list == ["on", "eco", "off"]
    assert heater.current_operation == "on"
    assert heater.target_temperature == 55.0

    written_modes = []
    state.coordinator.client = types.SimpleNamespace(
        is_flat_api=False, set_dhw_mode=written_modes.append,
    )

    async def add_executor_job(fn, *args):
        return fn(*args)

    state.hass.async_add_executor_job = add_executor_job
    state.coordinator.async_request_refresh = lambda: asyncio.sleep(0)
    heater.hass = state.hass

    asyncio.run(heater.async_set_operation_mode("off"))
    asyncio.run(heater.async_set_operation_mode("eco"))

    assert written_modes == [0, 2]


# ----------------------------------------------------------------------
# set_time_program service (per-day / multi-block schedule writes)
# ----------------------------------------------------------------------

def _service_hass():
    """Minimal hass stub capturing service registrations."""
    services = {}

    class _Services:
        def async_register(self, domain, service, handler, schema=None):
            services[(domain, service)] = (handler, schema)

        def has_service(self, domain, service):
            return (domain, service) in services

        def async_remove(self, domain, service):
            services.pop((domain, service), None)

    async def add_executor_job(fn, *args):
        return fn(*args)

    return types.SimpleNamespace(
        services=_Services(), async_add_executor_job=add_executor_job,
        _registered=services,
    ), services


def _run_service(platforms, handler_data, prog=7):
    """Invoke the registered set_time_program handler with a fake call."""
    import custom_components.elco_remocon as init_mod
    hass, services = _service_hass()
    calls = []
    coordinator = types.SimpleNamespace(
        client=types.SimpleNamespace(
            set_time_prog_week=lambda p, b: calls.append(("week", p, b)),
            set_time_prog_slice=lambda p, d, s, e: calls.append(("day", p, d, s, e)),
        ),
        async_request_refresh=lambda: asyncio.sleep(0),
        async_config_entry_first_refresh=lambda: asyncio.sleep(0),
    )
    entry = types.SimpleNamespace(
        entry_id="e1",
        data={"email": "e", "password": "p", "gateway_id": "GW123", "zone": "1"},
        async_on_unload=lambda fn: None,
        add_update_listener=lambda fn: {"unsub": lambda: None},
    )
    hass.data = {init_mod.DOMAIN: {}}
    hass.config_entries = types.SimpleNamespace(
        async_forward_entry_setups=lambda *a, **k: asyncio.sleep(0)
    )
    # coordinator ctor needs hass only for super(); bypass by calling the
    # handler registration directly through async_setup_entry is complex, so
    # call the module-level registration path with a patched coordinator.
    with patch.object(init_mod, "ElcoRemoconCoordinator", lambda hass, entry: coordinator):
        asyncio.run(init_mod.async_setup_entry(hass, entry))
    handler, _ = services[(init_mod.DOMAIN, "set_time_program")]
    call = types.SimpleNamespace(data=handler_data)
    asyncio.run(handler(call))
    return calls


def test_service_single_block_whole_week(platforms):
    from datetime import time as dt_time
    calls = _run_service(platforms, {
        "program": "dhw", "comfort_start": dt_time(6, 45), "comfort_end": dt_time(22, 0),
    })
    assert calls == [("week", 7, [("06:45", "22:00")])]


def test_service_single_day_uses_slice_write(platforms):
    from datetime import time as dt_time
    calls = _run_service(platforms, {
        "program": "heating_z1", "day": "wednesday",
        "comfort_start": dt_time(6, 0), "comfort_end": dt_time(8, 0),
    })
    assert calls == [("day", 1, 3, "06:00", "08:00")]  # wednesday = JS day 3


def test_service_multiple_blocks_week(platforms):
    from datetime import time as dt_time
    calls = _run_service(platforms, {
        "program": "dhw",
        "blocks": [[dt_time(6, 0), dt_time(8, 0)], [dt_time(17, 0), dt_time(22, 0)]],
    })
    assert calls == [("week", 7, [("06:00", "08:00"), ("17:00", "22:00")])]


def test_service_rejects_day_with_blocks(platforms):
    from datetime import time as dt_time
    with pytest.raises(ValueError):
        _run_service(platforms, {
            "program": "dhw", "day": "monday",
            "blocks": [[dt_time(6, 0), dt_time(8, 0)]],
        })


def test_service_rejects_missing_times(platforms):
    with pytest.raises(ValueError):
        _run_service(platforms, {"program": "dhw"})


# ----------------------------------------------------------------------
# Multi-entry routing: set_time_program must target the entry selected by
# gateway_id, not whichever entry was set up last (PR #32 Finding 2)
# ----------------------------------------------------------------------


def _multi_entry_hass():
    """hass stub with real registration bookkeeping (has_service/async_remove)
    and a config_entries registry addressable via async_get_entry."""
    import custom_components.elco_remocon as init_mod
    services = {}

    class _Services:
        def async_register(self, domain, service, handler, schema=None):
            services[(domain, service)] = (handler, schema)

        def has_service(self, domain, service):
            return (domain, service) in services

        def async_remove(self, domain, service):
            services.pop((domain, service), None)

    async def add_executor_job(fn, *args):
        return fn(*args)

    async def unload_platforms(*args, **kwargs):
        return True

    entries = {}
    hass = types.SimpleNamespace(
        services=_Services(), async_add_executor_job=add_executor_job,
        data={init_mod.DOMAIN: {}}, _registered=services,
    )
    hass.config_entries = types.SimpleNamespace(
        async_forward_entry_setups=lambda *a, **k: asyncio.sleep(0),
        async_get_entry=lambda entry_id: entries.get(entry_id),
        async_unload_platforms=unload_platforms,
    )
    return hass, services, entries


def _setup_entry(hass, entries, entry_id, gateway_id, calls):
    import custom_components.elco_remocon as init_mod
    coordinator = types.SimpleNamespace(
        client=types.SimpleNamespace(
            set_time_prog_week=lambda p, b: calls.append((entry_id, "week", p, b)),
            set_time_prog_slice=lambda p, d, s, e: calls.append((entry_id, "day", p, d, s, e)),
        ),
        async_request_refresh=lambda: asyncio.sleep(0),
        async_config_entry_first_refresh=lambda: asyncio.sleep(0),
    )
    entry = types.SimpleNamespace(
        entry_id=entry_id,
        data={"email": "e", "password": "p", "gateway_id": gateway_id, "zone": "1"},
        async_on_unload=lambda fn: None,
        add_update_listener=lambda fn: {"unsub": lambda: None},
    )
    entries[entry_id] = entry
    with patch.object(init_mod, "ElcoRemoconCoordinator", lambda hass, entry: coordinator):
        asyncio.run(init_mod.async_setup_entry(hass, entry))
    return entry


def _call_service(services, data):
    import custom_components.elco_remocon as init_mod
    handler, _ = services[(init_mod.DOMAIN, "set_time_program")]
    asyncio.run(handler(types.SimpleNamespace(data=data)))


def _two_entry_setup():
    hass, services, entries = _multi_entry_hass()
    calls = []
    entry_a = _setup_entry(hass, entries, "entry_a", "GW_A", calls)
    entry_b = _setup_entry(hass, entries, "entry_b", "GW_B", calls)
    return hass, services, entries, entry_a, entry_b, calls


def test_service_registered_once_across_multiple_entries(platforms):
    import custom_components.elco_remocon as init_mod
    hass, services, *_ = _two_entry_setup()
    key = (init_mod.DOMAIN, "set_time_program")
    assert hass.services.has_service(*key)
    assert list(services.keys()).count(key) == 1


def test_service_with_gateway_id_routes_to_matching_entry_only(platforms):
    from datetime import time as dt_time
    _, services, _, _, _, calls = _two_entry_setup()
    _call_service(services, {
        "program": "dhw", "gateway_id": "GW_A",
        "comfort_start": dt_time(6, 0), "comfort_end": dt_time(8, 0),
    })
    assert calls == [("entry_a", "week", 7, [("06:00", "08:00")])]

    calls.clear()
    _call_service(services, {
        "program": "heating_z1", "gateway_id": "GW_B", "day": "monday",
        "comfort_start": dt_time(17, 0), "comfort_end": dt_time(22, 0),
    })
    assert calls == [("entry_b", "day", 1, 1, "17:00", "22:00")]


def test_service_without_gateway_id_raises_with_multiple_entries(platforms):
    from datetime import time as dt_time
    _, services, _, _, _, calls = _two_entry_setup()
    with pytest.raises(ValueError, match="gateway_id"):
        _call_service(services, {
            "program": "dhw",
            "comfort_start": dt_time(6, 0), "comfort_end": dt_time(8, 0),
        })
    assert calls == []


def test_service_without_gateway_id_uses_single_entry(platforms):
    from datetime import time as dt_time
    hass, services, entries = _multi_entry_hass()
    calls = []
    _setup_entry(hass, entries, "entry_a", "GW_A", calls)
    _call_service(services, {
        "program": "dhw",
        "comfort_start": dt_time(6, 0), "comfort_end": dt_time(8, 0),
    })
    assert calls == [("entry_a", "week", 7, [("06:00", "08:00")])]


def test_service_with_unknown_gateway_id_raises(platforms):
    from datetime import time as dt_time
    _, services, _, _, _, calls = _two_entry_setup()
    with pytest.raises(ValueError, match="No elco_remocon config entry for gateway_id"):
        _call_service(services, {
            "program": "dhw", "gateway_id": "GW_UNKNOWN",
            "comfort_start": dt_time(6, 0), "comfort_end": dt_time(8, 0),
        })
    assert calls == []


def test_service_removed_after_all_entries_unloaded(platforms):
    import custom_components.elco_remocon as init_mod
    hass, services, _, entry_a, entry_b, _ = _two_entry_setup()
    key = (init_mod.DOMAIN, "set_time_program")
    assert hass.services.has_service(*key)

    asyncio.run(init_mod.async_unload_entry(hass, entry_a))
    assert hass.services.has_service(*key)  # one entry still loaded
    asyncio.run(init_mod.async_unload_entry(hass, entry_b))
    assert not hass.services.has_service(*key)


# ----------------------------------------------------------------------
# Regression: a day split across several plan entries must merge, not read empty
# ----------------------------------------------------------------------

SPLIT_DAY_PROG = {
    "timeProg": {
        "weeklyPlan": {
            "allowedTemp": [0, 1],
            "plans": [
                {"days": [{"day": 1, "slices": [{"from": 0, "temp": 0}]}]},
                {"days": [{"day": 1, "slices": [
                    {"from": 360, "temp": 1}, {"from": 1020, "temp": 0},
                ]}]},
                {"days": [{"day": 2, "slices": [{"from": 0, "temp": 0}, {"from": 360, "temp": 1}, {"from": 1020, "temp": 0}]}]},
            ],
        }
    }
}


def test_schedule_sensor_merges_day_split_across_plans(platforms):
    from custom_components.elco_remocon.sensor import _prog_day_slices, _prog_week_map, _prog_timeline
    # Monday (JS day 1) is split over two plan entries
    slices = _prog_day_slices(SPLIT_DAY_PROG, 1)
    assert len(slices) == 3
    week = _prog_week_map(SPLIT_DAY_PROG)
    assert [s["from"] for s in week["mon"]] == ["00:00", "06:00", "17:00"]
    tl = _prog_timeline(SPLIT_DAY_PROG, 1)
    assert tl[24] == "comfort" and tl[23] == "reduced" and tl[68] == "reduced"


def test_time_blocks_merge_day_split_across_plans(platforms):
    from custom_components.elco_remocon.time import _blocks_from_prog
    blocks = _blocks_from_prog(SPLIT_DAY_PROG, day=1)
    assert blocks == [(360, 1020)]


# --- flat plan-level shape (live gateway: days: [ints], slices at plan level) ---
FLAT_PLAN_PROG = {
    "timeProg": {
        "weeklyPlan": {
            "allowedTemp": [0, 1],
            "maxSwitches": 0,
            "plans": [
                {"days": [1, 2, 3, 4, 5, 6, 0],
                 "slices": [{"from": 0, "temp": 0}, {"from": 390, "temp": 1}, {"from": 1320, "temp": 0}]},
            ],
        }
    }
}


def test_schedule_sensor_reads_flat_plan_level_shape(platforms):
    from custom_components.elco_remocon.sensor import _prog_week_map, _prog_day_slices
    week = _prog_week_map(FLAT_PLAN_PROG)
    assert week["mon"] == [
        {"from": "00:00", "temp": 0},
        {"from": "06:30", "temp": 1},
        {"from": "22:00", "temp": 0},
    ]
    assert week["sun"] == week["mon"]
    assert len(_prog_day_slices(FLAT_PLAN_PROG, 3)) == 3


def test_blocks_from_prog_reads_flat_plan_level_shape(platforms):
    from custom_components.elco_remocon.time import _blocks_from_prog
    assert _blocks_from_prog(FLAT_PLAN_PROG, day=1) == [(390, 1320)]


def test_blocks_from_prog_per_day_flat_shape(platforms):
    # flat plan covers all days with one slice set; per-day extraction must
    # return the same block for each day and [] for days not in the plan
    from custom_components.elco_remocon.time import _blocks_from_prog
    for d in (1, 2, 3, 4, 5, 6, 0):
        assert _blocks_from_prog(FLAT_PLAN_PROG, day=d) == [(390, 1320)]