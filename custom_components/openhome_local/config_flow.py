"""Config flow for the NoCloud integration."""
from __future__ import annotations

import ipaddress
import logging
import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, OptionsFlow, ConfigFlow
from homeassistant.data_entry_flow import FlowResult
import homeassistant.helpers.config_validation as cv

from .const import (
    CONF_AUTO_ADOPT,
    CONF_ENABLED_FAMILIES,
    CONF_IGNORED_IPS,
    CONF_SCAN_INTERVAL,
    CONF_SUBNET,
    DEFAULT_AUTO_ADOPT,
    DEFAULT_IGNORED_IPS,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_SUBNET,
    DOMAIN,
    FAMILIES,
)

_LOGGER = logging.getLogger(__name__)

# Only families that are truly locally controllable can be enabled.
_LOCAL_FAMILY_OPTIONS = {
    family_id: meta["name"]
    for family_id, meta in FAMILIES.items()
    if meta.get("local")
}


def _ignored_ips_default(value: object) -> str:
    """Normalize a stored ``ignored_ips`` value into the form's string default.

    Config entries store ``ignored_ips`` as ``list[str]`` (parsed from the
    comma-separated form input by :func:`_parse_ignored_ips`), but the form
    field validates with ``cv.string``. Passing the stored LIST as the form
    default makes HA's schema validation reject the submit with a
    "field should be a string"-type error — so convert to a comma-separated
    string for display. Accepts ``None``, ``str`` and any iterable of IPs.
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple, set, frozenset)):
        return ", ".join(str(item) for item in value)
    return str(value)


def _user_schema(defaults: dict | None = None) -> vol.Schema:
    defaults = defaults or {}
    return vol.Schema(
        {
            vol.Required(
                CONF_SUBNET, default=defaults.get(CONF_SUBNET, DEFAULT_SUBNET)
            ): cv.string,
            vol.Required(
                CONF_SCAN_INTERVAL,
                default=defaults.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
            ): cv.positive_int,
            vol.Required(
                CONF_ENABLED_FAMILIES,
                default=defaults.get(
                    CONF_ENABLED_FAMILIES, list(_LOCAL_FAMILY_OPTIONS)
                ),
            ): cv.multi_select(_LOCAL_FAMILY_OPTIONS),
            vol.Optional(
                CONF_IGNORED_IPS,
                # stored value is list[str]; the cv.string field needs a
                # string default (user flow: DEFAULT_IGNORED_IPS list,
                # options flow: the stored list from the merged entry)
                default=_ignored_ips_default(
                    defaults.get(CONF_IGNORED_IPS, DEFAULT_IGNORED_IPS)
                ),
            ): cv.string,
            vol.Optional(
                CONF_AUTO_ADOPT,
                default=defaults.get(CONF_AUTO_ADOPT, DEFAULT_AUTO_ADOPT),
            ): cv.boolean,
        }
    )


def _parse_ignored_ips(raw: str) -> list[str]:
    return [item.strip() for item in str(raw).split(",") if item.strip()]


def _validate_subnet(raw: str) -> str:
    """Return the normalized subnet or raise ``vol.Invalid``."""
    try:
        network = ipaddress.ip_network(str(raw).strip(), strict=False)
    except ValueError as err:
        raise vol.Invalid(f"Invalid subnet: {err}") from err
    if network.num_addresses > 4096:
        raise vol.Invalid("Subnet too large - max /20 (4096 addresses)")
    return str(network)


class OpenHomeConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the initial user setup (single hub instance)."""

    VERSION = 1

    async def async_step_user(self, user_input: dict | None = None) -> FlowResult:
        if self._async_current_entries():
            return self.async_abort(reason="single_instance_allowed")

        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                user_input[CONF_SUBNET] = _validate_subnet(user_input[CONF_SUBNET])
            except vol.Invalid as err:
                errors[CONF_SUBNET] = "invalid_subnet"
                _LOGGER.debug("Subnet validation failed: %s", err)
            if not errors:
                user_input[CONF_IGNORED_IPS] = _parse_ignored_ips(
                    user_input.get(CONF_IGNORED_IPS, "")
                )
                return self.async_create_entry(title="NoCloud", data=user_input)

        return self.async_show_form(
            step_id="user",
            data_schema=_user_schema(),
            errors=errors,
        )

    @staticmethod
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return OpenHomeOptionsFlow()


class OpenHomeOptionsFlow(OptionsFlow):
    """Allow changing subnet / interval / families / ignores after setup."""

    async def async_step_init(self, user_input: dict | None = None) -> FlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                user_input[CONF_SUBNET] = _validate_subnet(user_input[CONF_SUBNET])
            except vol.Invalid:
                errors[CONF_SUBNET] = "invalid_subnet"
            if not errors:
                user_input[CONF_IGNORED_IPS] = _parse_ignored_ips(
                    user_input.get(CONF_IGNORED_IPS, "")
                )
                return self.async_create_entry(data=user_input)

        current = {**self.config_entry.data, **self.config_entry.options}
        return self.async_show_form(
            step_id="init",
            data_schema=_user_schema(current),
            errors=errors,
        )