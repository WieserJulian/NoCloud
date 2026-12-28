"""Offline smoke tests for the HA glue in ``custom_components/openhome_local``.

Home Assistant (and voluptuous) are NOT installed in the test env: a minimal
``voluptuous`` stub is injected into ``sys.modules`` and a ``FakeHass``
stands in for the HA instance. The config entry uses an EMPTY subnet so the
engine never touches the network (discovery is skipped entirely).

Covers: service registration/unregistration (H1), dynamic hub/entry
resolution, the synchronous ``_notify`` event wiring, M1 adopt guard,
m2 options-vs-data consistency and batched auto-adoption persistence.
"""
from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path

from custom_components.openhome_local.const import (
    CONF_ADOPTED_DEVICES,
    CONF_ENABLED_FAMILIES,
    CONF_IGNORED_IPS,
    CONF_REJECTED_IPS,
    CONF_SCAN_INTERVAL,
    CONF_SUBNET,
    DOMAIN,
    EVENT_OPENHOME_UPDATED,
)

INTEGRATION = "custom_components.openhome_local"


# ---------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------


def _install_vol_stub(monkeypatch):
    """Inject a minimal voluptuous stub (the real lib ships with HA only)."""
    stub = types.ModuleType("voluptuous")

    class _Stub:
        def __init__(self, *args, **kwargs):
            pass

    stub.Schema = _Stub
    stub.Required = _Stub
    stub.Optional = _Stub
    stub.In = _Stub
    monkeypatch.setitem(sys.modules, "voluptuous", stub)


class FakeEntry:
    def __init__(self, entry_id="entry-1", data=None, options=None):
        self.entry_id = entry_id
        self.data = dict(data or {})
        self.options = dict(options or {})


class FakeCall:
    """Mimics ``homeassistant.core.ServiceCall`` (attribute access)."""

    def __init__(self, data):
        self.data = data


class FakeBus:
    def __init__(self):
        self.events: list[tuple[str, dict | None]] = []

    def async_fire(self, event_type, event_data=None):
        self.events.append((event_type, event_data))


class FakeServices:
    def __init__(self):
        self.registered: dict[tuple[str, str], object] = {}

    def has_service(self, domain, name):
        return (domain, name) in self.registered

    def async_register(self, domain, name, handler, schema=None):
        self.registered[(domain, name)] = handler

    async def async_remove(self, domain, name):
        self.registered.pop((domain, name), None)


class FakeConfigEntries:
    def __init__(self):
        self.updates: list[tuple[str, dict | None]] = []

    async def async_update_entry(self, entry, *, data=None, **kwargs):
        self.updates.append((entry.entry_id, data))
        if data is not None:
            entry.data = dict(data)

    async def async_forward_entry_setups(self, entry, platforms):
        pass

    async def async_unload_platforms(self, entry, platforms):
        return True


class FakeConfig:
    def __init__(self, config_dir):
        self._config_dir = config_dir

    def path(self, *parts):
        return str(Path(self._config_dir, *parts))


class FakeHass:
    def __init__(self, config_dir):
        self.data: dict = {}
        self.bus = FakeBus()
        self.services = FakeServices()
        self.config_entries = FakeConfigEntries()
        self.config = FakeConfig(config_dir)
        self.tasks: list[asyncio.Task] = []

    def async_create_task(self, coro):
        task = asyncio.ensure_future(coro)
        self.tasks.append(task)
        return task


def make_entry(entry_id="entry-1", **overrides):
    """Config entry with an EMPTY subnet: the engine skips discovery."""
    data = {
        CONF_SUBNET: "",
        CONF_SCAN_INTERVAL: 60,
        CONF_ENABLED_FAMILIES: [],
        CONF_IGNORED_IPS: [],
        CONF_ADOPTED_DEVICES: [],
        CONF_REJECTED_IPS: [],
    }
    data.update(overrides)
    return FakeEntry(entry_id=entry_id, data=data)


async def _drain_tasks(hass):
    """Let scheduled persistence tasks run to completion."""
    for _ in range(10):
        pending = [task for task in hass.tasks if not task.done()]
        if not pending:
            return
        await asyncio.gather(*pending, return_exceptions=True)
    raise AssertionError("background tasks did not settle")


def adopted(ip, family="shelly"):
    return {
        "ip": ip,
        "family": family,
        "name": f"Auto {ip}",
        "local": True,
        "ports": [80],
        "attrs": {},
        "online": False,
        "discovered": True,
    }


# ---------------------------------------------------------------------------
# setup / teardown
# ---------------------------------------------------------------------------


async def test_setup_registers_services_and_starts_sweep(monkeypatch, tmp_path):
    _install_vol_stub(monkeypatch)
    import custom_components.openhome_local as oh_init

    hass = FakeHass(config_dir=str(tmp_path / "cfg"))
    entry = make_entry()

    assert await oh_init.async_setup_entry(hass, entry) is True
    try:
        assert oh_init.get_hub(hass) is not None
        for name in ("scan_now", "adopt_device", "reject_device"):
            assert hass.services.has_service(DOMAIN, name)
        # the setup sweep runs in the background (non-blocking)
        engine = oh_init.get_hub(hass).engine
        assert engine._task is not None and not engine._task.done()
    finally:
        assert await oh_init.async_unload_entry(hass, entry) is True

    # H1: services are gone after unload, hub data cleaned up
    assert not hass.services.has_service(DOMAIN, "scan_now")
    assert not hass.services.has_service(DOMAIN, "adopt_device")
    assert not hass.services.has_service(DOMAIN, "reject_device")
    assert DOMAIN not in hass.data


# ---------------------------------------------------------------------------
# adopt/reject services + event wiring
# ---------------------------------------------------------------------------


async def test_adopt_device_service_fires_event_and_persists(monkeypatch, tmp_path):
    _install_vol_stub(monkeypatch)
    import custom_components.openhome_local as oh_init

    hass = FakeHass(config_dir=str(tmp_path / "cfg"))
    entry = make_entry()
    await oh_init.async_setup_entry(hass, entry)
    try:
        hub = oh_init.get_hub(hass)
        handler = hass.services.registered[(DOMAIN, "adopt_device")]

        await handler(FakeCall({"ip": "192.168.1.177", "family": "shelly"}))

        # sync _notify: the updated event actually fires now
        assert EVENT_OPENHOME_UPDATED in [evt for evt, _ in hass.bus.events]
        # persisted exactly once, device live in the registry
        assert len(hass.config_entries.updates) == 1
        persisted = hass.config_entries.updates[0][1][CONF_ADOPTED_DEVICES]
        assert [device["ip"] for device in persisted] == ["192.168.1.177"]
        assert hub.device("192.168.1.177") is not None
    finally:
        await oh_init.async_unload_entry(hass, entry)


async def test_reject_device_service_persists(monkeypatch, tmp_path):
    _install_vol_stub(monkeypatch)
    import custom_components.openhome_local as oh_init

    hass = FakeHass(config_dir=str(tmp_path / "cfg"))
    entry = make_entry()
    await oh_init.async_setup_entry(hass, entry)
    try:
        hub = oh_init.get_hub(hass)
        handler = hass.services.registered[(DOMAIN, "reject_device")]

        await handler(FakeCall({"ip": "192.168.1.178"}))

        persisted = hass.config_entries.updates[0][1][CONF_REJECTED_IPS]
        assert persisted == ["192.168.1.178"]
        assert "192.168.1.178" in hub.engine.rejected_ips
    finally:
        await oh_init.async_unload_entry(hass, entry)


# ---------------------------------------------------------------------------
# batched auto-adoption persistence
# ---------------------------------------------------------------------------


async def test_auto_adopt_persistence_is_batched(monkeypatch, tmp_path):
    _install_vol_stub(monkeypatch)
    import custom_components.openhome_local as oh_init

    hass = FakeHass(config_dir=str(tmp_path / "cfg"))
    entry = make_entry()
    await oh_init.async_setup_entry(hass, entry)
    try:
        hub = oh_init.get_hub(hass)

        # one cycle auto-adopts TWO hosts -> ONE async_update_entry
        hub.engine.auto_adopted.append(adopted("192.168.1.201"))
        hub.engine.auto_adopted.append(adopted("192.168.1.202", "tuya"))
        hub.engine.notify_listeners()
        await _drain_tasks(hass)

        assert len(hass.config_entries.updates) == 1
        persisted = hass.config_entries.updates[0][1][CONF_ADOPTED_DEVICES]
        assert {device["ip"] for device in persisted} == {
            "192.168.1.201",
            "192.168.1.202",
        }

        # next cycle -> a second, separate update merged onto the first
        hub.engine.auto_adopted.append(adopted("192.168.1.203"))
        hub.engine.notify_listeners()
        await _drain_tasks(hass)

        assert len(hass.config_entries.updates) == 2
        persisted2 = hass.config_entries.updates[1][1][CONF_ADOPTED_DEVICES]
        assert len(persisted2) == 3  # merged, not overwritten
        assert {device["ip"] for device in persisted2} == {
            "192.168.1.201",
            "192.168.1.202",
            "192.168.1.203",
        }
    finally:
        await oh_init.async_unload_entry(hass, entry)


async def test_auto_adopt_same_ip_replaces_persisted_entry(monkeypatch, tmp_path):
    _install_vol_stub(monkeypatch)
    import custom_components.openhome_local as oh_init

    hass = FakeHass(config_dir=str(tmp_path / "cfg"))
    entry = make_entry(
        **{CONF_ADOPTED_DEVICES: [adopted("192.168.1.201", "tuya")]}
    )
    await oh_init.async_setup_entry(hass, entry)
    try:
        hub = oh_init.get_hub(hass)
        hub.engine.auto_adopted.append(adopted("192.168.1.201", "shelly"))
        hub.engine.notify_listeners()
        await _drain_tasks(hass)

        persisted = hass.config_entries.updates[0][1][CONF_ADOPTED_DEVICES]
        assert len(persisted) == 1  # same-IP replace, no duplicate
        assert persisted[0]["family"] == "shelly"
    finally:
        await oh_init.async_unload_entry(hass, entry)


# ---------------------------------------------------------------------------
# H1: reload-safe service handlers
# ---------------------------------------------------------------------------


async def test_stale_handler_resolves_fresh_hub_after_reload(monkeypatch, tmp_path):
    _install_vol_stub(monkeypatch)
    import custom_components.openhome_local as oh_init

    hass = FakeHass(config_dir=str(tmp_path / "cfg"))
    entry1 = make_entry(entry_id="entry-1")
    await oh_init.async_setup_entry(hass, entry1)

    # capture the handler, then unload (services get unregistered)
    stale_adopt = hass.services.registered[(DOMAIN, "adopt_device")]
    await oh_init.async_unload_entry(hass, entry1)
    assert not hass.services.has_service(DOMAIN, "adopt_device")

    # re-setup with a NEW entry
    entry2 = make_entry(entry_id="entry-2")
    await oh_init.async_setup_entry(hass, entry2)
    try:
        # the stale handler must act on the NEW hub/entry (dynamic resolution)
        await stale_adopt(FakeCall({"ip": "192.168.1.78", "family": "tuya"}))
        assert entry2.data[CONF_ADOPTED_DEVICES][0]["ip"] == "192.168.1.78"
        assert entry1.data.get(CONF_ADOPTED_DEVICES, []) == []
    finally:
        await oh_init.async_unload_entry(hass, entry2)


async def test_service_noop_when_integration_unloaded(monkeypatch, tmp_path):
    _install_vol_stub(monkeypatch)
    import custom_components.openhome_local as oh_init

    hass = FakeHass(config_dir=str(tmp_path / "cfg"))
    entry = make_entry()
    await oh_init.async_setup_entry(hass, entry)
    handler = hass.services.registered[(DOMAIN, "scan_now")]
    await oh_init.async_unload_entry(hass, entry)

    # hub gone -> handler must not raise (race-safe no-op)
    await handler({})


# ---------------------------------------------------------------------------
# M1: adopt guard (ignored / rejected / inventory IPs)
# ---------------------------------------------------------------------------


async def test_adopt_guard_blocks_ignored_rejected_inventory(monkeypatch, tmp_path):
    _install_vol_stub(monkeypatch)
    import custom_components.openhome_local as oh_init

    cfg_dir = tmp_path / "cfg" / "openhome_local"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "inventory.yaml").write_text(
        "- ip: 10.9.0.5\n  family: shelly\n  name: Inv\n  local: true\n",
        encoding="utf-8",
    )

    hass = FakeHass(config_dir=str(tmp_path / "cfg"))
    entry = make_entry(
        **{
            CONF_IGNORED_IPS: ["192.168.1.187"],
            CONF_REJECTED_IPS: ["192.168.1.178"],
        }
    )
    await oh_init.async_setup_entry(hass, entry)
    try:
        hub = oh_init.get_hub(hass)
        assert "10.9.0.5" in hub.inventory_ips  # config-dir inventory wins
        handler = hass.services.registered[(DOMAIN, "adopt_device")]

        for blocked in ("192.168.1.187", "192.168.1.178", "10.9.0.5"):
            await handler(FakeCall({"ip": blocked, "family": "shelly"}))

        assert hass.config_entries.updates == []  # nothing persisted
        assert hub.device("192.168.1.187") is None
        assert hub.device("10.9.0.5") is not None  # untouched inventory device

        # a free IP still adopts normally
        await handler(FakeCall({"ip": "192.168.1.177", "family": "shelly"}))
        assert len(hass.config_entries.updates) == 1
    finally:
        await oh_init.async_unload_entry(hass, entry)


# ---------------------------------------------------------------------------
# B4/B5: adopt handler rejects garbage IP / unsafe attrs (no traceback, no leak)
# ---------------------------------------------------------------------------

SECRET_VALUE = "hunter2-token-abc123"


async def test_adopt_device_invalid_ip_no_raise_clean_warning(
    monkeypatch, tmp_path, caplog
):
    _install_vol_stub(monkeypatch)
    import custom_components.openhome_local as oh_init

    hass = FakeHass(config_dir=str(tmp_path / "cfg"))
    entry = make_entry()
    await oh_init.async_setup_entry(hass, entry)
    try:
        hub = oh_init.get_hub(hass)
        handler = hass.services.registered[(DOMAIN, "adopt_device")]

        # the schema passes ANY string through — the handler must validate
        # and reject WITHOUT letting a ValueError escape
        await handler(FakeCall({"ip": "not-an-ip", "family": "shelly"}))

        assert hass.config_entries.updates == []  # nothing persisted
        assert entry.data[CONF_ADOPTED_DEVICES] == []
        assert hub.device("not-an-ip") is None
        warnings = [
            rec.getMessage() for rec in caplog.records if rec.levelname == "WARNING"
        ]
        assert any("adopt_device rejected" in msg for msg in warnings)
        assert any("not-an-ip" in msg for msg in warnings)
    finally:
        await oh_init.async_unload_entry(hass, entry)


async def test_adopt_device_unsafe_attrs_rejected_without_leak(
    monkeypatch, tmp_path, caplog
):
    _install_vol_stub(monkeypatch)
    import custom_components.openhome_local as oh_init

    hass = FakeHass(config_dir=str(tmp_path / "cfg"))
    entry = make_entry()
    await oh_init.async_setup_entry(hass, entry)
    try:
        hub = oh_init.get_hub(hass)
        handler = hass.services.registered[(DOMAIN, "adopt_device")]

        # attrs carrying a non-JSON value (set) must be rejected cleanly ...
        await handler(
            FakeCall(
                {
                    "ip": "192.168.1.90",
                    "family": "shelly",
                    "attrs": {"token": SECRET_VALUE, "tags": {SECRET_VALUE}},
                }
            )
        )

        assert hass.config_entries.updates == []  # nothing persisted
        assert entry.data[CONF_ADOPTED_DEVICES] == []
        assert hub.device("192.168.1.90") is None
        # ... with a warning that names the TYPE/PATH but NEVER the value
        all_messages = [rec.getMessage() for rec in caplog.records]
        assert any("adopt_device rejected" in msg for msg in all_messages)
        assert all(SECRET_VALUE not in msg for msg in all_messages)
    finally:
        await oh_init.async_unload_entry(hass, entry)


async def test_adopt_device_unknown_family_no_raise(monkeypatch, tmp_path, caplog):
    _install_vol_stub(monkeypatch)
    import custom_components.openhome_local as oh_init

    hass = FakeHass(config_dir=str(tmp_path / "cfg"))
    entry = make_entry()
    await oh_init.async_setup_entry(hass, entry)
    try:
        handler = hass.services.registered[(DOMAIN, "adopt_device")]

        # the offline vol stub does not enforce vol.In — the handler itself
        # must absorb the family ValueError (previously an ugly traceback)
        await handler(FakeCall({"ip": "192.168.1.91", "family": "smarttv"}))

        assert hass.config_entries.updates == []
        assert entry.data[CONF_ADOPTED_DEVICES] == []
        assert any(
            "adopt_device rejected" in rec.getMessage() for rec in caplog.records
        )
    finally:
        await oh_init.async_unload_entry(hass, entry)


# ---------------------------------------------------------------------------
# m2: options overlay consistent between setup and handlers
# ---------------------------------------------------------------------------


async def test_options_overlay_used_by_setup_and_handlers(monkeypatch, tmp_path):
    _install_vol_stub(monkeypatch)
    import custom_components.openhome_local as oh_init

    hass = FakeHass(config_dir=str(tmp_path / "cfg"))
    entry = FakeEntry(
        data={
            CONF_SUBNET: "",
            CONF_SCAN_INTERVAL: 60,
            CONF_ENABLED_FAMILIES: [],
            CONF_IGNORED_IPS: [],
            CONF_REJECTED_IPS: [],
        },
        options={CONF_SCAN_INTERVAL: 120, CONF_REJECTED_IPS: ["192.168.1.188"]},
    )
    await oh_init.async_setup_entry(hass, entry)
    try:
        hub = oh_init.get_hub(hass)
        assert hub.engine.scan_interval == 120  # options win at setup

        handler = hass.services.registered[(DOMAIN, "reject_device")]
        await handler(FakeCall({"ip": "192.168.1.189"}))

        # handler persists on top of the OPTIONS list (merged config),
        # not on the stale entry.data list
        persisted = hass.config_entries.updates[0][1][CONF_REJECTED_IPS]
        assert persisted == ["192.168.1.188", "192.168.1.189"]
        assert "192.168.1.189" in hub.engine.rejected_ips
    finally:
        await oh_init.async_unload_entry(hass, entry)


# ---------------------------------------------------------------------------
# auto_adopt config option plumbing
# ---------------------------------------------------------------------------


async def test_auto_adopt_option_reaches_engine(monkeypatch, tmp_path):
    _install_vol_stub(monkeypatch)
    import custom_components.openhome_local as oh_init

    hass = FakeHass(config_dir=str(tmp_path / "cfg"))

    entry_default = make_entry()  # key absent -> default ON
    await oh_init.async_setup_entry(hass, entry_default)
    assert oh_init.get_hub(hass).engine.auto_adopt is True
    await oh_init.async_unload_entry(hass, entry_default)

    entry_off = make_entry(auto_adopt=False)
    await oh_init.async_setup_entry(hass, entry_off)
    assert oh_init.get_hub(hass).engine.auto_adopt is False
    await oh_init.async_unload_entry(hass, entry_off)