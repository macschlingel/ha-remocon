"""Stub out the `homeassistant` package for standalone unit tests.

These tests exercise custom_components/elco_remocon/api.py in isolation and
never touch Home Assistant itself, but importing that module still goes
through the package's __init__.py (and coordinator.py), which import real
`homeassistant` symbols. Installing the full `homeassistant` PyPI package
just to satisfy those imports would be a heavy, unnecessary dependency for
what these tests actually check, so provide minimal stand-in modules instead.
"""
import sys
import types


def _module(name: str) -> types.ModuleType:
    mod = sys.modules.get(name)
    if mod is None:
        mod = types.ModuleType(name)
        sys.modules[name] = mod
    return mod


ha = _module("homeassistant")
ha.__path__ = []  # mark as a package

config_entries = _module("homeassistant.config_entries")
config_entries.ConfigEntry = type("ConfigEntry", (), {})


class _ConfigFlow:
    """Small stand-in for the config flow base used by unit tests."""

    def __init_subclass__(cls, *, domain=None, **kwargs):
        super().__init_subclass__(**kwargs)

    async def async_set_unique_id(self, unique_id):
        self.unique_id = unique_id

    def _abort_if_unique_id_configured(self):
        return None

    def _async_current_entries(self):
        return getattr(self, "entries", [])

    def async_abort(self, *, reason):
        return {"type": "abort", "reason": reason}

    def async_create_entry(self, *, title, data):
        return {
            "type": "create_entry",
            "title": title,
            "data": data,
            "unique_id": self.unique_id,
        }


config_entries.ConfigFlow = _ConfigFlow


class _OptionsFlow:
    """Small stand-in for the options flow base used by unit tests."""

    def __init__(self, config_entry=None):
        if config_entry is not None:
            self.config_entry = config_entry

    def async_show_form(self, *, step_id, data_schema=None, errors=None):
        return {"type": "form", "step_id": step_id, "data_schema": data_schema, "errors": errors or {}}

    def async_create_entry(self, *, title, data):
        return {"type": "create_entry", "title": title, "data": data}


config_entries.OptionsFlow = _OptionsFlow

const = _module("homeassistant.const")
const.CONF_EMAIL = "email"
const.CONF_PASSWORD = "password"
const.Platform = types.SimpleNamespace(
    CLIMATE="climate",
    SENSOR="sensor",
    BINARY_SENSOR="binary_sensor",
    NUMBER="number",
    SELECT="select",
    WATER_HEATER="water_heater",
    SWITCH="switch",
    TIME="time",
)

core = _module("homeassistant.core")
core.HomeAssistant = type("HomeAssistant", (), {})
core.ServiceCall = type("ServiceCall", (), {})

data_entry_flow = _module("homeassistant.data_entry_flow")
data_entry_flow.FlowResult = dict

vol = _module("voluptuous")
vol.Schema = lambda schema: schema
vol.Required = lambda key, **kwargs: key
vol.Optional = lambda key, **kwargs: key
vol.In = lambda container: container
vol.All = lambda *validators: validators[-1] if validators else (lambda v: v)
vol.Length = lambda **kwargs: None
vol.Coerce = lambda typ: (lambda v: typ(v))
vol.Range = lambda min=None, max=None: (lambda v: v)

helpers_config_validation = _module("homeassistant.helpers.config_validation")
helpers_config_validation.time = lambda v: v
helpers_config_validation.string = lambda v: v
helpers_config_validation.ensure_list = lambda v: v if isinstance(v, list) else [v]

helpers = _module("homeassistant.helpers")
helpers.__path__ = []
update_coordinator = _module("homeassistant.helpers.update_coordinator")
update_coordinator.DataUpdateCoordinator = type(
    "DataUpdateCoordinator",
    (),
    {"__class_getitem__": classmethod(lambda cls, item: cls)},
)
update_coordinator.UpdateFailed = type("UpdateFailed", (Exception,), {})

exceptions = _module("homeassistant.exceptions")
exceptions.ConfigEntryAuthFailed = type("ConfigEntryAuthFailed", (Exception,), {})
