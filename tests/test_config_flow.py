"""Offline tests for the NoCloud config flow.

Home Assistant and voluptuous are NOT installed in the test env, so this
module injects FUNCTIONAL-enough stubs into ``sys.modules`` (installed once
per test module via an autouse fixture, restored afterwards):

* ``voluptuous`` — ``Schema`` validates/calls per-key validators and, like
  the real lib (0.15.x), RUNS A FIELD'S DEFAULT through its validator when
  the key is absent from the submit; ``Required``/``Optional`` markers
  remember key + default so tests can inspect the built schema.
* ``homeassistant.config_entries`` — ``ConfigFlow`` tolerates the
  ``domain=...`` class keyword via ``__init_subclass__``; plus the form /
  create-entry / abort plumbing the flow code calls.
* ``homeassistant.data_entry_flow`` — ``FlowResult`` (annotation only).
* ``homeassistant.helpers.config_validation`` — ``string``, ``positive_int``,
  ``boolean``, ``multi_select`` with real type checks. The ``string`` stub
  rejects non-str values with the same error family the user saw on submit
  ("field should be a string").

Regression covered: the ``ignored_ips`` form field (``cv.string``) used to
carry a LIST default (``DEFAULT_IGNORED_IPS`` / the stored list in the
options flow). Because voluptuous validates a field's DEFAULT against its
validator when the key is absent from the submit, that list default made
HA's schema validation reject the submit with a "value should be a string"
error. The default is now normalized to a comma-separated string by
``_ignored_ips_default``.
"""
from __future__ import annotations

import sys
import types

import pytest

from custom_components.openhome_local.const import (
    CONF_AUTO_ADOPT,
    CONF_ENABLED_FAMILIES,
    CONF_IGNORED_IPS,
    CONF_SCAN_INTERVAL,
    CONF_SUBNET,
    DEFAULT_IGNORED_IPS,
)

# ---------------------------------------------------------------------------
# stub modules (functional enough for schema inspection + validation)
# ---------------------------------------------------------------------------

_UNSET = object()


def _build_vol_stub():
    stub = types.ModuleType("voluptuous")

    class Invalid(Exception):
        """Raised for invalid values (mirrors ``voluptuous.Invalid``)."""

    class Marker:
        def __init__(self, key, default=_UNSET, **kwargs):
            self.key = key
            self.default = default
            self.required = False

    class Required(Marker):
        def __init__(self, key, default=_UNSET, **kwargs):
            super().__init__(key, default, **kwargs)
            self.required = True

    class Optional(Marker):
        pass

    class In:
        def __init__(self, container):
            self.container = container

        def __call__(self, value):
            if value not in self.container:
                raise Invalid(f"value not in {self.container!r}: {value!r}")
            return value

    class Schema:
        def __init__(self, schema):
            self.schema = dict(schema) if isinstance(schema, dict) else {}

        def __call__(self, data):
            if not isinstance(data, dict):
                raise Invalid("expected dict")
            out: dict = {}
            for marker, validator in self.schema.items():
                if marker.key in data:
                    value = data[marker.key]
                    out[marker.key] = (
                        validator(value) if callable(validator) else value
                    )
                elif marker.default is not _UNSET:
                    # Real voluptuous (0.15.x) RUNS THE DEFAULT through the
                    # validator when the key is absent from the submitted
                    # data. Mirroring that here is what lets these tests
                    # catch default/type mismatches such as the ignored_ips
                    # list-default bug (see regression tests below).
                    value = marker.default
                    out[marker.key] = (
                        validator(value) if callable(validator) else value
                    )
                elif marker.required:
                    raise Invalid(f"required key not provided: {marker.key}")
            return out

    stub.Invalid = Invalid
    stub.Marker = Marker
    stub.Required = Required
    stub.Optional = Optional
    stub.In = In
    stub.Schema = Schema
    return stub


def _build_ha_stubs(vol_stub):
    """Stub the ``homeassistant`` packages against the given vol stub."""
    ha = types.ModuleType("homeassistant")
    ha.__path__ = []  # mark as package so submodule imports resolve
    ha_config_entries = types.ModuleType("homeassistant.config_entries")
    ha_data_entry_flow = types.ModuleType("homeassistant.data_entry_flow")
    ha_helpers = types.ModuleType("homeassistant.helpers")
    ha_helpers.__path__ = []
    ha_cv = types.ModuleType("homeassistant.helpers.config_validation")

    class ConfigEntry:
        """Type-annotation stand-in only."""

    class _FlowHandler:
        """Shared flow plumbing (real HA: both flows extend FlowHandler)."""

        def async_abort(self, *, reason, **kwargs):
            return {"type": "abort", "reason": reason}

        def async_show_form(self, step_id, data_schema=None, errors=None, **kw):
            return {
                "type": "form",
                "step_id": step_id,
                "data_schema": data_schema,
                "errors": errors or {},
            }

        def async_create_entry(self, title=None, data=None, **kwargs):
            return {"type": "create_entry", "title": title, "data": data}

    class ConfigFlow(_FlowHandler):
        """Tolerates class keywords like ``domain=...`` (as real HA does)."""

        def __init_subclass__(cls, **kwargs):
            super().__init_subclass__()

        def __init__(self, *args, **kwargs):
            self._current_entries: list = []

        def _async_current_entries(self):
            return list(self._current_entries)

    class OptionsFlow(_FlowHandler):
        def __init__(self, *args, **kwargs):
            self.config_entry = None

    ha_config_entries.ConfigEntry = ConfigEntry
    ha_config_entries.ConfigFlow = ConfigFlow
    ha_config_entries.OptionsFlow = OptionsFlow
    ha_data_entry_flow.FlowResult = dict  # annotation-only stand-in

    # cv stubs: real type checks, error messages in the family the user saw
    def string(value):
        if isinstance(value, str):
            return value
        raise Invalid_msg(f"field should be a string (got {type(value).__name__})")

    def positive_int(value):
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise Invalid_msg("expected a positive integer")
        return value

    def boolean(value):
        if not isinstance(value, bool):
            raise Invalid_msg("expected a boolean")
        return value

    def multi_select(options):
        options = dict(options)

        def validator(value):
            if not isinstance(value, list) or not all(
                isinstance(item, str) for item in value
            ):
                raise Invalid_msg("expected a list of option values")
            unknown = [item for item in value if item not in options]
            if unknown:
                raise Invalid_msg(f"value(s) not in options: {unknown}")
            return value

        return validator

    # the cv stubs need the SAME Invalid class the voluptuous stub exports
    Invalid_msg = vol_stub.Invalid

    ha_cv.string = string
    ha_cv.positive_int = positive_int
    ha_cv.boolean = boolean
    ha_cv.multi_select = multi_select

    ha.config_entries = ha_config_entries
    ha.data_entry_flow = ha_data_entry_flow
    ha.helpers = ha_helpers
    ha_helpers.config_validation = ha_cv

    modules = {
        "voluptuous": vol_stub,
        "homeassistant": ha,
        "homeassistant.config_entries": ha_config_entries,
        "homeassistant.data_entry_flow": ha_data_entry_flow,
        "homeassistant.helpers": ha_helpers,
        "homeassistant.helpers.config_validation": ha_cv,
    }
    symbols = {
        "ConfigFlow": ConfigFlow,
        "OptionsFlow": OptionsFlow,
        "ConfigEntry": ConfigEntry,
    }
    return modules, symbols


class _FakeEntry:
    """Mimics a config entry (data + options overlay)."""

    def __init__(self, data=None, options=None):
        self.data = dict(data or {})
        self.options = dict(options or {})


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module", autouse=True)
def _stub_modules():
    """Install the HA/voluptuous stubs once for this test module."""
    vol_stub = _build_vol_stub()
    modules, _symbols = _build_ha_stubs(vol_stub)

    saved = {name: sys.modules.get(name) for name in modules}
    sys.modules.update(modules)
    try:
        yield
    finally:
        for name, prev in saved.items():
            if prev is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = prev


@pytest.fixture()
def cf(_stub_modules):
    """Import the config-flow module against the installed stubs."""
    import custom_components.openhome_local.config_flow as module

    return module


# ---------------------------------------------------------------------------
# helpers to introspect a stubbed schema
# ---------------------------------------------------------------------------


def _schema_parts(schema):
    """Return ``(defaults, validators)`` dicts keyed by config key."""
    defaults: dict = {}
    validators: dict = {}
    for marker, validator in schema.schema.items():
        defaults[marker.key] = marker.default
        validators[marker.key] = validator
    return defaults, validators


def _realistic_input(**overrides):
    data = {
        CONF_SUBNET: "192.168.1.0/24",
        CONF_SCAN_INTERVAL: 60,
        CONF_ENABLED_FAMILIES: ["shelly", "tuya"],
        CONF_IGNORED_IPS: "10.0.0.1, 10.0.0.2",
        CONF_AUTO_ADOPT: True,
    }
    data.update(overrides)
    return data


# ---------------------------------------------------------------------------
# pure helpers: _parse_ignored_ips
# ---------------------------------------------------------------------------


def test_parse_ignored_ips_splits_and_strips(cf):
    assert cf._parse_ignored_ips("10.0.0.1, 10.0.0.2") == ["10.0.0.1", "10.0.0.2"]
    assert cf._parse_ignored_ips("10.0.0.1") == ["10.0.0.1"]
    assert cf._parse_ignored_ips("") == []
    assert cf._parse_ignored_ips("  ,  ") == []
    assert cf._parse_ignored_ips("a,,b") == ["a", "b"]


# ---------------------------------------------------------------------------
# pure helpers: _validate_subnet
# ---------------------------------------------------------------------------


def test_validate_subnet_normalizes(cf):
    assert cf._validate_subnet("192.168.1.0/24") == "192.168.1.0/24"
    # strict=False: host bits are masked off; surrounding spaces are trimmed
    assert cf._validate_subnet("  10.0.0.5/24 ") == "10.0.0.0/24"
    # boundary: /20 == 4096 addresses is still allowed (max is > 4096)
    assert cf._validate_subnet("192.168.16.0/20") == "192.168.16.0/20"


def test_validate_subnet_rejects_garbage(cf):
    with pytest.raises(cf.vol.Invalid):
        cf._validate_subnet("not-a-subnet")


def test_validate_subnet_rejects_oversized(cf):
    with pytest.raises(cf.vol.Invalid):
        cf._validate_subnet("10.0.0.0/8")  # millions of addresses


# ---------------------------------------------------------------------------
# pure helpers: _ignored_ips_default (the bug fix)
# ---------------------------------------------------------------------------


def test_ignored_ips_default_conversions(cf):
    assert cf._ignored_ips_default(None) == ""
    assert cf._ignored_ips_default([]) == ""
    assert cf._ignored_ips_default(["10.0.0.1", "10.0.0.2"]) == "10.0.0.1, 10.0.0.2"
    assert cf._ignored_ips_default(("10.0.0.1",)) == "10.0.0.1"
    assert cf._ignored_ips_default("10.0.0.1, 10.0.0.2") == "10.0.0.1, 10.0.0.2"


def test_ignored_ips_default_roundtrip_list_str_list(cf):
    """Stored list -> form string -> parsed list must be lossless."""
    stored = ["10.0.0.1", "10.0.0.2", "192.168.1.77"]
    assert cf._parse_ignored_ips(cf._ignored_ips_default(stored)) == stored
    # the shipped empty default round-trips to an empty list
    assert cf._parse_ignored_ips(cf._ignored_ips_default(DEFAULT_IGNORED_IPS)) == []


# ---------------------------------------------------------------------------
# schema defaults are type-consistent (regression for the submit bug)
# ---------------------------------------------------------------------------


def test_user_schema_defaults_type_consistent(cf):
    defaults, validators = _schema_parts(cf._user_schema())

    assert isinstance(defaults[CONF_SUBNET], str)
    assert isinstance(defaults[CONF_SCAN_INTERVAL], int)
    assert isinstance(defaults[CONF_ENABLED_FAMILIES], list)
    # REGRESSION: ignored_ips default MUST be a string (cv.string field);
    # it used to be the raw DEFAULT_IGNORED_IPS list -> submit validation
    # failed with a "field should be a string"-type error.
    assert isinstance(defaults[CONF_IGNORED_IPS], str)
    assert defaults[CONF_IGNORED_IPS] == ""
    assert isinstance(defaults[CONF_AUTO_ADOPT], bool)
    # every multi-select default must be a subset of its options
    assert set(defaults[CONF_ENABLED_FAMILIES]) <= set(cf._LOCAL_FAMILY_OPTIONS)
    # building schemas must not mutate the shipped constant
    assert DEFAULT_IGNORED_IPS == []


def test_options_schema_defaults_converts_stored_list(cf):
    """Options flow re-display: the stored LIST becomes a string default."""
    stored = {
        CONF_SUBNET: "10.0.0.0/24",
        CONF_SCAN_INTERVAL: 120,
        CONF_ENABLED_FAMILIES: ["shelly"],
        CONF_IGNORED_IPS: ["10.9.0.1", "10.9.0.2"],
        CONF_AUTO_ADOPT: False,
    }
    defaults, _validators = _schema_parts(cf._user_schema(stored))

    assert isinstance(defaults[CONF_IGNORED_IPS], str)
    assert defaults[CONF_IGNORED_IPS] == "10.9.0.1, 10.9.0.2"
    # ... and the string default parses back to the stored list
    assert cf._parse_ignored_ips(defaults[CONF_IGNORED_IPS]) == stored[CONF_IGNORED_IPS]
    # other fields pass through unchanged
    assert defaults[CONF_SUBNET] == "10.0.0.0/24"
    assert defaults[CONF_SCAN_INTERVAL] == 120
    assert defaults[CONF_AUTO_ADOPT] is False


def test_schema_validates_realistic_submit(cf):
    """A realistic form submit (all values at their field types) passes."""
    schema = cf._user_schema()
    user_input = _realistic_input()
    assert schema(user_input) == user_input


def test_schema_rejects_list_where_string_expected(cf):
    """Documents WHY the default must be a string: a LIST value for the
    ``cv.string`` field is rejected — exactly the pre-fix submit failure."""
    schema = cf._user_schema()
    with pytest.raises(cf.vol.Invalid):
        schema(_realistic_input(**{CONF_IGNORED_IPS: ["10.0.0.1"]}))


def test_schema_rejects_wrong_types_for_other_fields(cf):
    schema = cf._user_schema()
    with pytest.raises(cf.vol.Invalid):
        schema(_realistic_input(**{CONF_SCAN_INTERVAL: "fast"}))
    with pytest.raises(cf.vol.Invalid):
        schema(_realistic_input(**{CONF_ENABLED_FAMILIES: "shelly"}))
    with pytest.raises(cf.vol.Invalid):
        schema(_realistic_input(**{CONF_AUTO_ADOPT: "yes"}))
    with pytest.raises(cf.vol.Invalid):
        schema(_realistic_input(**{CONF_ENABLED_FAMILIES: ["echo"]}))  # not local


# ---------------------------------------------------------------------------
# regression: voluptuous validates DEFAULTS (the submit-bug mechanism)
# ---------------------------------------------------------------------------


def test_schema_accepts_submit_with_ignored_ips_key_omitted(cf):
    """The FIXED behavior: omitting the optional ``ignored_ips`` key passes.

    Pre-fix this raised a "value should be a string" error, because the
    field's default was a LIST and voluptuous validates a field's default
    against its validator when the key is absent from the submit.
    """
    schema = cf._user_schema()
    submit = {
        CONF_SUBNET: "192.168.1.0/24",
        CONF_SCAN_INTERVAL: 60,
        CONF_ENABLED_FAMILIES: ["shelly"],
        CONF_AUTO_ADOPT: True,
        # note: CONF_IGNORED_IPS deliberately omitted
    }
    result = schema(submit)
    assert result[CONF_IGNORED_IPS] == ""  # string default filled in


def test_root_cause_list_default_is_validated_against_string(cf):
    """Direct demonstration of the mechanism behind the bug.

    A ``cv.string`` field whose default is a LIST fails validation when the
    key is absent — voluptuous runs the default through ``cv.string``, which
    rejects list/dict values. This is exactly what the old ``ignored_ips``
    default (the ``DEFAULT_IGNORED_IPS`` list) triggered on submit.
    """
    schema = cf.vol.Schema(
        {cf.vol.Optional("ignored_ips", default=["10.0.0.1"]): cf.cv.string}
    )
    with pytest.raises(cf.vol.Invalid):
        schema({})


def test_root_cause_string_default_passes(cf):
    """Same field but with a STRING default: validation passes."""
    schema = cf.vol.Schema(
        {cf.vol.Optional("ignored_ips", default=""): cf.cv.string}
    )
    assert schema({}) == {"ignored_ips": ""}


def test_multi_select_accepts_valid_list_and_empty_list(cf):
    """``cv.multi_select`` (enabled_families) accepts lists of valid keys.

    It can only ever raise "Not a list" / "<value> is not a valid option" —
    never a "should be a string" error, so the Families field was never the
    true source of the reported submit error.
    """
    schema = cf._user_schema()
    # non-empty list of valid family ids
    assert schema(_realistic_input(**{CONF_ENABLED_FAMILIES: ["shelly", "tuya"]}))
    # an empty list is allowed by multi_select
    assert schema(_realistic_input(**{CONF_ENABLED_FAMILIES: []}))[
        CONF_ENABLED_FAMILIES
    ] == []


def test_multi_select_rejects_non_list_and_unknown_keys(cf):
    """``cv.multi_select`` rejects a bare string and unknown option values."""
    schema = cf._user_schema()
    with pytest.raises(cf.vol.Invalid):
        schema(_realistic_input(**{CONF_ENABLED_FAMILIES: "shelly"}))
    with pytest.raises(cf.vol.Invalid):
        schema(_realistic_input(**{CONF_ENABLED_FAMILIES: ["echo"]}))


def test_enabled_families_default_validated_when_omitted(cf):
    """Omitting ``enabled_families`` fills the (valid) all-families default.

    The default is a list of valid option keys, so validating it against
    ``cv.multi_select`` passes — unlike the old list-default ``ignored_ips``,
    whose default failed the ``cv.string`` validator.
    """
    schema = cf._user_schema()
    submit = {
        CONF_SUBNET: "192.168.1.0/24",
        CONF_SCAN_INTERVAL: 60,
        CONF_AUTO_ADOPT: True,
        # CONF_ENABLED_FAMILIES deliberately omitted
    }
    result = schema(submit)
    assert set(result[CONF_ENABLED_FAMILIES]) <= set(cf._LOCAL_FAMILY_OPTIONS)


# ---------------------------------------------------------------------------
# user flow
# ---------------------------------------------------------------------------


async def test_user_step_shows_form_with_string_default(cf):
    flow = cf.OpenHomeConfigFlow()
    result = await flow.async_step_user(None)

    assert result["type"] == "form"
    assert result["step_id"] == "user"
    defaults, _validators = _schema_parts(result["data_schema"])
    assert isinstance(defaults[CONF_IGNORED_IPS], str)
    assert defaults[CONF_IGNORED_IPS] == ""


async def test_user_step_creates_entry_with_parsed_ips(cf):
    flow = cf.OpenHomeConfigFlow()
    result = await flow.async_step_user(
        _realistic_input(**{CONF_IGNORED_IPS: "10.0.0.1, 10.0.0.2"})
    )

    assert result["type"] == "create_entry"
    assert result["title"] == "NoCloud"
    data = result["data"]
    # stored type stays list[str] (consumed by adopt_guard as Iterable[str])
    assert data[CONF_IGNORED_IPS] == ["10.0.0.1", "10.0.0.2"]
    assert data[CONF_SUBNET] == "192.168.1.0/24"


async def test_user_step_invalid_subnet_shows_form_errors(cf):
    flow = cf.OpenHomeConfigFlow()
    result = await flow.async_step_user(
        _realistic_input(**{CONF_SUBNET: "garbage"})
    )

    assert result["type"] == "form"
    assert result["errors"] == {CONF_SUBNET: "invalid_subnet"}


async def test_user_step_aborts_when_instance_exists(cf):
    flow = cf.OpenHomeConfigFlow()
    flow._current_entries = ["existing-entry"]
    result = await flow.async_step_user(None)

    assert result["type"] == "abort"
    assert result["reason"] == "single_instance_allowed"


def test_config_flow_class_defines_version(cf):
    # the class body (``domain=DOMAIN`` keyword) imported cleanly
    assert cf.OpenHomeConfigFlow.VERSION == 1


# ---------------------------------------------------------------------------
# options flow
# ---------------------------------------------------------------------------


async def test_options_flow_form_default_is_string(cf):
    flow = cf.OpenHomeOptionsFlow()
    flow.config_entry = _FakeEntry(
        data={
            CONF_SUBNET: "192.168.1.0/24",
            CONF_SCAN_INTERVAL: 60,
            CONF_ENABLED_FAMILIES: ["shelly"],
            CONF_IGNORED_IPS: ["10.9.0.1", "10.9.0.2"],
            CONF_AUTO_ADOPT: True,
        }
    )
    result = await flow.async_step_init(None)

    assert result["type"] == "form"
    assert result["step_id"] == "init"
    defaults, _validators = _schema_parts(result["data_schema"])
    # REGRESSION: stored list must NOT leak into the cv.string field default
    assert isinstance(defaults[CONF_IGNORED_IPS], str)
    assert defaults[CONF_IGNORED_IPS] == "10.9.0.1, 10.9.0.2"


async def test_options_flow_options_overlay_wins(cf):
    flow = cf.OpenHomeOptionsFlow()
    flow.config_entry = _FakeEntry(
        data={CONF_SCAN_INTERVAL: 60, CONF_IGNORED_IPS: ["10.9.0.1"]},
        options={CONF_SCAN_INTERVAL: 120, CONF_IGNORED_IPS: []},
    )
    result = await flow.async_step_init(None)

    defaults, _validators = _schema_parts(result["data_schema"])
    assert defaults[CONF_SCAN_INTERVAL] == 120  # options win
    assert defaults[CONF_IGNORED_IPS] == ""  # empty options list -> ""


async def test_options_flow_submits_parsed_list(cf):
    flow = cf.OpenHomeOptionsFlow()
    flow.config_entry = _FakeEntry(data={})
    result = await flow.async_step_init(
        _realistic_input(**{CONF_IGNORED_IPS: "10.9.0.1"})
    )

    assert result["type"] == "create_entry"
    assert result["data"][CONF_IGNORED_IPS] == ["10.9.0.1"]


async def test_options_flow_invalid_subnet_shows_form_errors(cf):
    flow = cf.OpenHomeOptionsFlow()
    flow.config_entry = _FakeEntry(data={})
    result = await flow.async_step_init(
        _realistic_input(**{CONF_SUBNET: "10.0.0.0/8"})  # too large
    )

    assert result["type"] == "form"
    assert result["errors"] == {CONF_SUBNET: "invalid_subnet"}


def test_async_get_options_flow_returns_options_flow(cf):
    options_flow = cf.OpenHomeConfigFlow.async_get_options_flow(_FakeEntry())
    assert isinstance(options_flow, cf.OpenHomeOptionsFlow)