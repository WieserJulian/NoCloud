"""LAN discovery for OpenHome: concurrent TCP port probing.

Discovery is intentionally dependency-free (pure ``asyncio``) so it can be
unit-tested without Home Assistant. It answers two questions per host:
"is it up?" and "which of the known service ports are open?".

Deliberately free of Home Assistant imports (see ``tests/test_discovery.py``).
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
from typing import Iterable, Iterator

_LOGGER = logging.getLogger(__name__)

#: Ports probed per family (used to confirm/enrich inventory matches).
FAMILY_PROBE_PORTS: dict[str, tuple[int, ...]] = {
    "shelly": (80, 443),
    "meross": (1883, 80),
    "tuya": (6668,),
    "camera": (554, 80),
    "energy": (80, 443, 502),
    "climate": (502, 1883, 80, 443),
    "infra": (23, 80, 443, 5000, 5001),
}

#: Fallback port set when no family hints are available.
DEFAULT_PROBE_PORTS: tuple[int, ...] = (23, 80, 443, 502, 554, 1883, 5000, 6668)


def iter_hosts(subnet: str) -> Iterator[str]:
    """Yield all host addresses of *subnet* (e.g. ``"192.168.1.0/24"``)."""
    network = ipaddress.ip_network(subnet, strict=False)
    for addr in network.hosts():
        yield str(addr)


def ports_for_families(families: Iterable[str]) -> tuple[int, ...]:
    """Union of the probe ports of the given families (deduplicated, sorted)."""
    ports: set[int] = set()
    for family in families:
        ports.update(FAMILY_PROBE_PORTS.get(family, ()))
    return tuple(sorted(ports)) or DEFAULT_PROBE_PORTS


async def probe_port(ip: str, port: int, timeout: float = 1.0) -> bool:
    """Return ``True`` if TCP *port* on *ip* accepts a connection."""
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(ip, port), timeout
        )
    except asyncio.CancelledError:
        raise
    except Exception as err:  # noqa: BLE001 - scanner must never raise
        _LOGGER.debug("Probe %s:%s failed: %s", ip, port, err)
        return False
    try:
        writer.close()
        await writer.wait_closed()
    except Exception:  # noqa: BLE001 - closing must not fail the scan
        pass
    return True


async def scan_host(
    ip: str,
    ports: Iterable[int],
    timeout: float = 1.0,
    semaphore: asyncio.Semaphore | None = None,
) -> list[int]:
    """Return the list of open TCP *ports* on *ip*."""
    sem = semaphore or asyncio.Semaphore(len(list(ports)) or 1)

    async def check(port: int) -> int | None:
        async with sem:
            return port if await probe_port(ip, port, timeout) else None

    results = await asyncio.gather(*(check(port) for port in ports))
    return [port for port in results if port is not None]


async def scan_subnet(
    subnet: str,
    ports: Iterable[int] = DEFAULT_PROBE_PORTS,
    timeout: float = 1.0,
    concurrency: int = 64,
    exclude: Iterable[str] = (),
) -> dict[str, list[int]]:
    """Scan *subnet* and return ``{ip: [open ports]}`` for hosts with any open port."""
    sem = asyncio.Semaphore(concurrency)
    excluded = {ip.strip() for ip in exclude if ip and ip.strip()}
    found: dict[str, list[int]] = {}

    async def work(ip: str) -> None:
        if ip in excluded:
            return
        open_ports = await scan_host(ip, ports, timeout, sem)
        if open_ports:
            found[ip] = open_ports

    await asyncio.gather(*(work(ip) for ip in iter_hosts(subnet)))
    _LOGGER.debug("Discovery found %d hosts with open ports", len(found))
    return found